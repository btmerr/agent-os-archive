"""One-shot migration from the historical Markdown backlog to graph Ideas."""

from __future__ import annotations

import hashlib
from pathlib import Path
import re

from .service import MissionService

_SECTION = re.compile(r"^## ([A-D])(?:\.|\b)")
_ITEM = re.compile(r"^- \[[ xX]\] (.+)$")
_POINTER = """## B–D. Graph backlog

Queued work from the former B, C, and D sections now lives in the append-only
Idea graph. Use the cockpit Backlog panel, Agent API, or MCP tools to review and
start planning it.
"""


def parse_backlog(text: str) -> list[dict[str, str]]:
    """Return ordered top-level checklist entries from B/C/D only."""
    entries: list[dict[str, str]] = []
    section: str | None = None
    current: dict[str, str] | None = None
    for line in text.splitlines():
        heading = _SECTION.match(line)
        if heading:
            if current:
                entries.append(current)
                current = None
            section = heading.group(1)
            continue
        if line.startswith("## "):
            if current:
                entries.append(current)
                current = None
            section = None
            continue
        item = _ITEM.match(line) if section in {"B", "C", "D"} else None
        if item:
            if current:
                entries.append(current)
            current = {"section": section, "text": item.group(1).strip()}
        elif current and (line.startswith("  ") or line.startswith("\t")):
            continuation = line.strip()
            if continuation:
                current["text"] += " " + continuation
        elif current:
            entries.append(current)
            current = None
    if current:
        entries.append(current)
    return entries


def entry_digest(entry: dict[str, str]) -> str:
    value = f"agentos-backlog-v1\n{entry['section']}\n{entry['text']}"
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def cutover_text(source: str) -> str:
    """Preserve the full pre-B prefix and post-D Standing constraints."""
    b_match = re.search(r"^## B(?:\.|\b).*$", source, re.MULTILINE)
    standing = re.search(r"^## Standing constraints.*$", source, re.MULTILINE)
    if not b_match or not standing or standing.start() <= b_match.start():
        raise ValueError("backlog must contain B and Standing constraints sections")
    prefix = source[:b_match.start()].rstrip()
    suffix = source[standing.start():].lstrip()
    return f"{prefix}\n\n{_POINTER}\n{suffix}".rstrip() + "\n"


def import_backlog(
    service: MissionService, path: Path, *, repo_root: str, actor: str = "backlog-import",
) -> dict[str, int]:
    """Append missing entries, then atomically publish the reduced document."""
    source = path.read_text(encoding="utf-8")
    entries = parse_backlog(source)
    represented = {
        str(node.provenance.get("import_digest"))
        for node in service.graph.iter_type("Idea")
        if node.provenance.get("import_digest")
    }
    imported = skipped = 0
    for entry in entries:
        digest = entry_digest(entry)
        if digest in represented:
            skipped += 1
            continue
        service.queue_idea(
            entry["text"], repo_root, actor, tags=[entry["section"]],
            import_digest=digest,
        )
        represented.add(digest)
        imported += 1

    reduced = cutover_text(source)
    temporary = path.with_name(f".{path.name}.agentos-import.tmp")
    try:
        temporary.write_text(reduced, encoding="utf-8")
        temporary.replace(path)
    finally:
        if temporary.exists():
            temporary.unlink()
    return {"imported": imported, "skipped": skipped, "total": len(entries)}
