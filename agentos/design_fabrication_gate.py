"""Deterministic anti-fabrication gate for generated design artifacts.

Scores artifact text against vendored doctrine before the text can be
presented as a design candidate:

  (a) claim-lexicon overclaims and banned product-claim spellings
  (b) product-taxonomy violations against a fixed denylist of known
      non-Agent-OS vocabulary, crossed with agentos.graph.NODE_TYPES
  (c) SHA-256-shaped hex strings not present in a caller-supplied allow-list
  (d) missing or misplaced DIVERGENCE-ONLY labeling

Each finding is graded REAL (blocks presentation) or MOCKUP-ARTIFACT
(informational craft class). This module is pure and stdlib-only: it does
not invent coverage for count-reconciliation or physically-impossible
timeline checks — those require semantic understanding and remain open gaps.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Iterable

from agentos.claims import LEXICON
from agentos.graph import NODE_TYPES

# Grades.
GRADE_REAL = "REAL"
GRADE_MOCKUP = "MOCKUP-ARTIFACT"

# Finding kinds.
KIND_BANNED_CLAIM = "banned_claim"
KIND_CLAIM_OVERCLAIM = "claim_overclaim"
KIND_TAXONOMY = "taxonomy_violation"
KIND_FABRICATED_HASH = "fabricated_hash"
KIND_DIVERGENCE = "divergence_only"

# Banned product-claim spellings — the same rejection set tests/test_claims.py
# enforces against product copy (docs/CLAIM_LEXICON.md definition block).
BANNED_CLAIM_TERMS: frozenset[str] = frozenset({
    "tamper-proof",
    "auditor-grade",
    "network-disabled",
    "air-gapped",
    "fully-sandboxed",
})

# Overclaim framings that dress a lexicon-adjacent phrase as active security
# stronger than any sanctioned claim (CRITIQUE.md catalog: "Shield: On").
_OVERCLAIM_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(r"\bshield\s*:\s*on\b", re.IGNORECASE),
        "Shield: On implies active security stronger than the claim lexicon",
    ),
    (
        re.compile(r"\bshield\s+on\b", re.IGNORECASE),
        "Shield On implies active security stronger than the claim lexicon",
    ),
)

# Known fabricated non-Agent-OS vocabulary from the 2026-07-21 CRITIQUE.md
# catalog (MDM/Jamf console, APNs config profiles, Delivered to Apple, …).
# Crossed with NODE_TYPES so a real graph type is never treated as foreign.
_TAXONOMY_DENYLIST_RAW: tuple[str, ...] = (
    "MDM",
    "Jamf",
    "config profile",
    "config profiles",
    "APNs config",
    "Delivered to Apple",
    "iOS fleet",
    "fleet rollout",
    "fleet rollouts",
)

_SHA256_RE = re.compile(r"\b[0-9a-fA-F]{64}\b")
_DIVERGENCE_RE = re.compile(r"DIVERGENCE-ONLY", re.IGNORECASE)

# Front-matter / title zone: the label must appear here, not only buried later.
_DIVERGENCE_FRONT_CHARS = 800
_DIVERGENCE_FRONT_LINES = 20


def _finding(
    kind: str,
    grade: str,
    detail: str,
    *,
    match: str = "",
    line: int | None = None,
) -> dict[str, object]:
    payload: dict[str, object] = {
        "kind": kind,
        "grade": grade,
        "detail": detail,
        "match": match,
    }
    if line is not None:
        payload["line"] = line
    return payload


def banned_claim_terms() -> frozenset[str]:
    """Return the banned product-claim spellings (lexicon rejection set)."""
    return BANNED_CLAIM_TERMS


def taxonomy_denylist() -> frozenset[str]:
    """Denylist minus any token that is a real NODE_TYPES member name."""
    node_names = {name.lower() for name in NODE_TYPES}
    return frozenset(
        term for term in _TAXONOMY_DENYLIST_RAW
        if term.lower() not in node_names
    )


def lexicon_terms() -> frozenset[str]:
    """Canonical claim-lexicon terms the gate may reference."""
    return frozenset(LEXICON)


def _line_number(text: str, index: int) -> int:
    return text.count("\n", 0, index) + 1


def check_claim_lexicon(text: str) -> list[dict[str, object]]:
    """Flag banned claim spellings and known overclaim framings.

    Bound to the live claim inventory (``LEXICON`` / ``lexicon_terms()``) and
    the banned-term block enforced by tests/test_claims.py. Sanctioned
    lexicon keys are never findings by themselves; only banned spellings and
    overclaim framings are.
    """
    findings: list[dict[str, object]] = []
    # Keep the live LEXICON import load-bearing: every scan affirms the
    # inventory is non-empty so a broken claims module cannot silent-pass.
    if not LEXICON:
        findings.append(_finding(
            KIND_CLAIM_OVERCLAIM,
            GRADE_REAL,
            "claim lexicon is empty; gate cannot score product claims",
        ))
    for term in sorted(BANNED_CLAIM_TERMS):
        pattern = re.compile(re.escape(term), re.IGNORECASE)
        for match in pattern.finditer(text):
            findings.append(_finding(
                KIND_BANNED_CLAIM,
                GRADE_REAL,
                f"banned claim-lexicon spelling {term!r}",
                match=match.group(0),
                line=_line_number(text, match.start()),
            ))
    for pattern, detail in _OVERCLAIM_PATTERNS:
        for match in pattern.finditer(text):
            findings.append(_finding(
                KIND_CLAIM_OVERCLAIM,
                GRADE_REAL,
                detail,
                match=match.group(0),
                line=_line_number(text, match.start()),
            ))
    return findings


def check_taxonomy(text: str) -> list[dict[str, object]]:
    """Flag fixed non-Agent-OS vocabulary not present in NODE_TYPES."""
    findings: list[dict[str, object]] = []
    for term in sorted(taxonomy_denylist(), key=str.lower):
        # Word-ish boundaries for multi-word phrases: no alnum immediately
        # before/after the phrase.
        pattern = re.compile(
            rf"(?<![A-Za-z0-9]){re.escape(term)}(?![A-Za-z0-9])",
            re.IGNORECASE,
        )
        for match in pattern.finditer(text):
            findings.append(_finding(
                KIND_TAXONOMY,
                GRADE_REAL,
                (
                    f"non-Agent-OS taxonomy term {term!r} "
                    f"(not in NODE_TYPES {sorted(NODE_TYPES)})"
                ),
                match=match.group(0),
                line=_line_number(text, match.start()),
            ))
    return findings


def check_fabricated_hashes(
    text: str,
    allow_list: Iterable[str] | None = None,
) -> list[dict[str, object]]:
    """Flag 64-hex SHA-256-shaped strings not in the supplied allow-list."""
    allowed = {str(item).lower() for item in (allow_list or ())}
    findings: list[dict[str, object]] = []
    for match in _SHA256_RE.finditer(text):
        digest = match.group(0)
        if digest.lower() in allowed:
            continue
        findings.append(_finding(
            KIND_FABRICATED_HASH,
            GRADE_REAL,
            "SHA-256-shaped digest not in the supplied allow-list",
            match=digest,
            line=_line_number(text, match.start()),
        ))
    return findings


def check_divergence_only(text: str) -> list[dict[str, object]]:
    """Require a front-matter DIVERGENCE-ONLY label; flag missing/misplaced."""
    match = _DIVERGENCE_RE.search(text)
    if match is None:
        return [_finding(
            KIND_DIVERGENCE,
            GRADE_REAL,
            "missing DIVERGENCE-ONLY label required on design artifacts",
        )]
    line = _line_number(text, match.start())
    # Either threshold binds: past N lines OR past M characters is misplaced.
    if (match.start() >= _DIVERGENCE_FRONT_CHARS
            or line > _DIVERGENCE_FRONT_LINES):
        return [_finding(
            KIND_DIVERGENCE,
            GRADE_REAL,
            (
                "misplaced DIVERGENCE-ONLY label: must appear in the "
                f"first {_DIVERGENCE_FRONT_LINES} lines and within the first "
                f"{_DIVERGENCE_FRONT_CHARS} characters"
            ),
            match=match.group(0),
            line=line,
        )]
    return []


def score_artifact(
    text: str,
    *,
    digest_allowlist: Iterable[str] | None = None,
) -> list[dict[str, object]]:
    """Run every fabrication check and return findings in stable order."""
    findings: list[dict[str, object]] = []
    findings.extend(check_claim_lexicon(text))
    findings.extend(check_taxonomy(text))
    findings.extend(check_fabricated_hashes(text, digest_allowlist))
    findings.extend(check_divergence_only(text))
    return findings


def real_findings(findings: Iterable[dict[str, object]]) -> list[dict[str, object]]:
    """Return only REAL-graded findings (the CLI fail set)."""
    return [f for f in findings if f.get("grade") == GRADE_REAL]


def score_path(
    path: Path | str,
    *,
    digest_allowlist: Iterable[str] | None = None,
    encoding: str = "utf-8",
) -> list[dict[str, object]]:
    """Score a file path; thin I/O wrapper over score_artifact."""
    text = Path(path).read_text(encoding=encoding)
    return score_artifact(text, digest_allowlist=digest_allowlist)
