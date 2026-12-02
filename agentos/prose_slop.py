"""Mechanical prose-slop detection for owner-facing text.

Agent OS already fights code slop (the structure ratchet, slopfix); this
is the same idea for prose. The Oracle and the Brain write text Brian
reads on his phone — decision questions, delivery titles, success
criteria, reports — and generated prose drifts toward recognizable
filler: banned marketing words, throat-clearing openers, "not X, it's Y"
contrasts, em-dash chains. The authority for what counts as slop is
docs/PROSE_STYLE.md (distilled 2026-08-24 from the stop-slop and
no-ai-slop skills plus Brian's standing write-plainly rules); this module
is its bounded mechanical half. Findings are ADVISORY: prose judgment
stays human, the detector only names evidence.
"""

from __future__ import annotations

import re

# Single words whose presence is near-certain filler in mission prose.
# Curated subset of the authority list: every entry has essentially no
# legitimate use in a spec, report, or decision question about this
# repository. Words with real technical senses (harness, robust as an API
# name, etc.) are deliberately absent — matches are whole-word and
# case-insensitive, so keep this list conservative.
BANNED_WORDS = (
    "delve", "delving", "leverage", "leveraging", "utilize", "utilizing",
    "facilitate", "empower", "streamline", "seamless", "seamlessly",
    "cutting-edge", "game-changer", "transformative", "supercharge",
    "paradigm", "tapestry", "multifaceted", "meticulous", "elevate",
    "ever-evolving", "revolutionize", "groundbreaking",
)

# Multi-word phrases that delay or inflate the point.
BANNED_PHRASES = (
    "it's worth noting", "it is worth noting", "it's important to note",
    "it is important to note", "at the end of the day", "at its core",
    "in today's world", "in the age of", "the reality is", "going forward",
    "let's dive in", "deep dive", "in the world of", "needless to say",
    "in this article", "this changes everything", "this is huge",
)

# Structural tells, each with a short human name.
_STRUCTURES = (
    ("not-x-but-y contrast",
     re.compile(r"\bnot (?:just|only|merely|simply)\b[^.\n]{0,80}\b(?:but|it'?s)\b",
                re.IGNORECASE)),
    ("em-dash chain",
     re.compile(r"—[^—\n]{1,60}—")),
    ("throat-clearing opener",
     re.compile(r"(?im)^(?:here'?s (?:what|why|how|the)|let'?s (?:dive|explore|unpack)|"
                r"in this (?:section|document|report))\b")),
    ("vague magnitude claim",
     re.compile(r"(?i)\b(?:significantly|dramatically|drastically|greatly|vastly)\s+"
                r"(?:improv|enhanc|boost|reduc|increas)")),
)

_WORD_RE = re.compile(
    r"(?i)\b(" + "|".join(re.escape(word) for word in BANNED_WORDS) + r")\b")
_PHRASE_RE = re.compile(
    "(?i)(" + "|".join(re.escape(phrase) for phrase in BANNED_PHRASES) + ")")


def prose_slop_findings(text: str, *, limit: int = 12) -> list[dict]:
    """Named, quotable slop findings in ``text`` (empty when clean).

    Each finding carries the pattern name and the exact matched excerpt so
    a reader can check the evidence — never a score or a rewrite.
    """
    if not isinstance(text, str) or not text:
        return []
    findings: list[dict] = []

    def _record(pattern: str, excerpt: str) -> None:
        if len(findings) < limit:
            findings.append({"pattern": pattern, "excerpt": excerpt[:80]})

    for match in _WORD_RE.finditer(text):
        _record("banned word", match.group(0))
    for match in _PHRASE_RE.finditer(text):
        _record("banned phrase", match.group(0))
    for name, pattern in _STRUCTURES:
        for match in pattern.finditer(text):
            _record(name, match.group(0))
    return findings


def prose_slop_summary(fields: dict[str, str], *, limit: int = 12) -> list[str]:
    """Advisory one-line findings across named owner-facing fields."""
    lines: list[str] = []
    for field, text in fields.items():
        for finding in prose_slop_findings(text, limit=limit - len(lines)):
            lines.append(
                f"{field}: {finding['pattern']} — {finding['excerpt']!r}")
        if len(lines) >= limit:
            break
    return lines
