#!/usr/bin/env python3
"""Generate the iOS app icon (1024x1024 PNG) in the system's voice.

Composition: the near-black instrument ground (--bg dark), an icon-specific
box-drawing corner connector, and the reserved-amber needs-you block —
the timeline pointing at the thing that needs you. Axis-aligned rects
only, so the PNG is written with the stdlib (zlib + struct); the repo
stays zero-dependency and the bytes stay deterministic. Enforced by
tests/test_ios_theme.py (regenerates and diffs).

All colors resolve through the IOS-ICON-COLOR-AUTHORITY table in
docs/design/DESIGN_SYSTEM.md. Token-backed entries are joined to the existing
IOS-COLOR-TOKENS authority; the connector is an explicit icon-only authority.

The iOS squircle mask clips corners (~220px radius at 1024), so the
motif stays well inside the safe area; no bezel ring for that reason.
"""
from __future__ import annotations

import re
import struct
import sys
import zlib
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DESIGN_MD = REPO_ROOT / "docs" / "design" / "DESIGN_SYSTEM.md"
OUTPUT = (
    REPO_ROOT
    / "apps" / "ios" / "AgentOS" / "Assets.xcassets"
    / "AppIcon.appiconset" / "AppIcon1024.png"
)

SIZE = 1024
HEX = re.compile(r"^#[0-9a-fA-F]{6}$")
ICON_SLOTS = ("icon-background", "icon-connector", "icon-amber")


def _table_rows(md_text: str, marker: str) -> list[list[str]]:
    """Return data rows from one explicitly fenced authority table."""
    match = re.search(
        rf"<!-- BEGIN {re.escape(marker)} -->(.*?)<!-- END {re.escape(marker)} -->",
        md_text,
        re.DOTALL,
    )
    if match is None:
        raise SystemExit(f"missing icon color authority table: {marker}")
    rows = []
    for line in match.group(1).splitlines():
        line = line.strip()
        if not line.startswith("|"):
            continue
        cells = [cell.strip() for cell in line.strip("|").split("|")]
        if all(set(cell) <= set("-: ") for cell in cells):
            continue
        rows.append(cells)
    if len(rows) < 2:
        raise SystemExit(f"malformed icon color authority table: {marker}")
    return rows[1:]


def _ticks(value: str) -> str:
    return value.strip().strip("`").strip()


def _token_colors(md_text: str) -> dict[str, dict[str, str]]:
    colors = {}
    for cells in _table_rows(md_text, "IOS-COLOR-TOKENS"):
        if len(cells) != 4:
            raise SystemExit("malformed icon color token authority row")
        slot, dark, light = map(_ticks, cells[:3])
        if not HEX.fullmatch(dark) or not HEX.fullmatch(light):
            raise SystemExit(f"malformed icon color token: {slot}")
        colors[slot] = {"dark": dark, "light": light}
    return colors


def icon_colors(md_text: str) -> dict[str, tuple[int, int, int]]:
    """Resolve every required icon slot, failing closed on authority drift."""
    tokens = _token_colors(md_text)
    authority = {}
    for cells in _table_rows(md_text, "IOS-ICON-COLOR-AUTHORITY"):
        if len(cells) != 4:
            raise SystemExit("malformed icon color authority row")
        slot, source, appearance = map(_ticks, cells[:3])
        if slot not in ICON_SLOTS:
            raise SystemExit(f"unknown icon color authority slot: {slot}")
        if slot in authority:
            raise SystemExit(f"duplicate icon color authority slot: {slot}")
        if appearance == "icon-specific":
            if not HEX.fullmatch(source):
                raise SystemExit(f"malformed icon color authority slot: {slot}")
            value = source
        else:
            if appearance not in {"dark", "light"} or source not in tokens:
                raise SystemExit(f"malformed icon color authority slot: {slot}")
            value = tokens[source][appearance]
        authority[slot] = tuple(bytes.fromhex(value[1:]))
    for slot in ICON_SLOTS:
        if slot not in authority:
            raise SystemExit(f"missing icon color authority slot: {slot}")
    return authority


def _chunk(tag: bytes, payload: bytes) -> bytes:
    return (
        struct.pack(">I", len(payload))
        + tag
        + payload
        + struct.pack(">I", zlib.crc32(tag + payload) & 0xFFFFFFFF)
    )


def generate(md_text: str | None = None) -> bytes:
    colors = icon_colors(
        DESIGN_MD.read_text(encoding="utf-8") if md_text is None else md_text
    )
    background = colors["icon-background"]
    connector = colors["icon-connector"]
    amber = colors["icon-amber"]
    # (x0, y0, x1, y1, color) — half-open pixel ranges.
    rects = (
        (300, 256, 324, 668, connector),
        (300, 644, 452, 668, connector),
        (500, 528, 756, 784, amber),
    )
    raw = bytearray()
    for y in range(SIZE):
        raw.append(0)  # filter type: none
        row = bytearray(bytes(background) * SIZE)
        for x0, y0, x1, y1, color in rects:
            if y0 <= y < y1:
                row[x0 * 3 : x1 * 3] = bytes(color) * (x1 - x0)
        raw += row
    ihdr = struct.pack(">IIBBBBB", SIZE, SIZE, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", zlib.compress(bytes(raw), 9))
        + _chunk(b"IEND", b"")
    )


def main() -> int:
    png = generate()
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT.write_bytes(png)
    print(f"wrote {OUTPUT.relative_to(REPO_ROOT)} ({len(png)} bytes)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
