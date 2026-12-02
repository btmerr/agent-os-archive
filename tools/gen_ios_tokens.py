#!/usr/bin/env python3
"""Generate apps/ios/AgentOS/Theme/Tokens.swift from the design authority.

Source of truth: the three explicit machine-readable tables in
docs/design/DESIGN_SYSTEM.md, each fenced by BEGIN/END HTML comments:

  * IOS-COLOR-TOKENS  -> DS.<slot> dynamic light/dark colors
  * IOS-GRID-TOKENS   -> DS.<token> CGFloat grid quanta
  * IOS-TYPE-ROLES    -> DSType.<role> dual-voice type roles

Nothing about type or grid is hard-coded here anymore; every governed value
comes from an authority table. The north-star comps carry composition, never
exact values, and the shipped web CSS is a different set — neither is a valid
source. Output is deterministic and enforced by tests/test_ios_theme.py, which
regenerates and diffs, and independently checks each governed table is bound.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DESIGN_MD = REPO_ROOT / "docs" / "design" / "DESIGN_SYSTEM.md"
OUTPUT = REPO_ROOT / "apps" / "ios" / "AgentOS" / "Theme" / "Tokens.swift"

EXPECTED_COLOR_SLOTS = 9
HEX = re.compile(r"^#[0-9a-fA-F]{6}$")
# SwiftUI enum cases we are willing to emit verbatim from the authority.
VOICES = {"proportional", "mono"}
WEIGHTS = {"ultraLight", "thin", "light", "regular", "medium", "semibold",
           "bold", "heavy", "black"}
TEXT_STYLES = {"largeTitle", "title", "title2", "title3", "headline", "body",
               "callout", "subheadline", "footnote", "caption", "caption2"}


def _table_rows(md_text: str, marker: str) -> list[list[str]]:
    """Return the data rows (header/separator dropped) of a fenced table."""
    match = re.search(
        rf"<!-- BEGIN {re.escape(marker)} -->(.*?)<!-- END {re.escape(marker)} -->",
        md_text,
        re.DOTALL,
    )
    if match is None:
        raise SystemExit(f"missing authority table: {marker}")
    rows = []
    for line in match.group(1).splitlines():
        line = line.strip()
        if not line.startswith("|"):
            continue
        cells = [cell.strip() for cell in line.strip("|").split("|")]
        if all(set(cell) <= set("-: ") for cell in cells):
            continue  # header/body separator row
        rows.append(cells)
    if not rows:
        raise SystemExit(f"authority table {marker} has no rows")
    return rows[1:]  # drop the header row


def _ticks(value: str) -> str:
    return value.strip().strip("`").strip()


def _camel(slug: str) -> str:
    head, *rest = slug.split("-")
    return head + "".join(word.capitalize() for word in rest)


def _job(text: str) -> str:
    return text.replace("**", "").strip()


def _colors(md_text: str) -> list[tuple[str, str, str, str]]:
    out = []
    for cells in _table_rows(md_text, "IOS-COLOR-TOKENS"):
        slot, dark, light, job = cells[0], cells[1], cells[2], cells[3]
        slug = _ticks(slot).lstrip("-")
        dark_hex, light_hex = _ticks(dark), _ticks(light)
        for hexval in (dark_hex, light_hex):
            if not HEX.match(hexval):
                raise SystemExit(f"bad color hex {hexval!r} in IOS-COLOR-TOKENS")
        out.append((slug, dark_hex[1:], light_hex[1:], _job(job)))
    if len(out) != EXPECTED_COLOR_SLOTS:
        raise SystemExit(
            f"expected {EXPECTED_COLOR_SLOTS} color rows, found {len(out)}"
        )
    return out


def _grid(md_text: str) -> list[tuple[str, str, str]]:
    out = []
    for cells in _table_rows(md_text, "IOS-GRID-TOKENS"):
        token, value, job = _ticks(cells[0]), _ticks(cells[1]), cells[2]
        if not re.match(r"^[a-zA-Z][a-zA-Z0-9]*$", token):
            raise SystemExit(f"bad grid token name {token!r}")
        if not re.match(r"^[0-9]+$", value):
            raise SystemExit(f"grid token {token} value {value!r} must be integer pt")
        out.append((token, value, _job(job)))
    if not out:
        raise SystemExit("IOS-GRID-TOKENS produced no tokens")
    return out


def _type_roles(md_text: str) -> list[tuple[str, str, str, str, str, str]]:
    out = []
    for cells in _table_rows(md_text, "IOS-TYPE-ROLES"):
        role, voice, size, weight, style, job = (
            _ticks(cells[0]), _ticks(cells[1]), _ticks(cells[2]),
            _ticks(cells[3]), _ticks(cells[4]), cells[5],
        )
        if voice not in VOICES:
            raise SystemExit(f"role {role}: voice {voice!r} not in {sorted(VOICES)}")
        if not re.match(r"^[0-9]+$", size):
            raise SystemExit(f"role {role}: size {size!r} must be integer pt")
        if weight not in WEIGHTS:
            raise SystemExit(f"role {role}: weight {weight!r} not a SwiftUI weight")
        if style not in TEXT_STYLES:
            raise SystemExit(f"role {role}: style {style!r} not a SwiftUI text style")
        out.append((role, voice, size, weight, style, _job(job)))
    if not out:
        raise SystemExit("IOS-TYPE-ROLES produced no roles")
    return out


def generate(md_text: str) -> str:
    colors = _colors(md_text)
    grid = _grid(md_text)
    roles = _type_roles(md_text)

    lines = [
        "// GENERATED by tools/gen_ios_tokens.py — DO NOT EDIT.",
        "// Source: docs/design/DESIGN_SYSTEM.md authority tables",
        "//   IOS-COLOR-TOKENS · IOS-GRID-TOKENS · IOS-TYPE-ROLES.",
        "// Enforced by tests/test_ios_theme.py (regenerates and diffs).",
        "",
        "import SwiftUI",
        "import UIKit",
        "",
        "/// The approved token set; light/dark colors resolve per trait.",
        "nonisolated enum DS {",
        '    /// Grid quanta at reference scale (DESIGN_SYSTEM.md "Grid and spacing").',
    ]
    grid_width = max(len(token) for token, _, _ in grid)
    for token, value, job in grid:
        lines.append(
            f"    static let {token.ljust(grid_width)} : CGFloat = {value}"
            f"   // {job}"
        )
    lines.append("")
    name_width = max(len(_camel(slug)) for slug, _, _, _ in colors)
    for slug, dark, light, job in colors:
        name = _camel(slug).ljust(name_width)
        lines.append(
            f"    static let {name} = dyn(0x{dark.upper()}, 0x{light.upper()})  // {job}"
        )
    lines += [
        "",
        "    private static func dyn(_ dark: UInt32, _ light: UInt32) -> Color {",
        "        Color(UIColor { traits in",
        "            // simctl and UIKit can briefly deliver a contrast-only trait",
        "            // collection with an unspecified appearance while Increase",
        "            // Contrast changes. Preserve the active appearance instead of",
        "            // resolving half the palette as light against a dark ground.",
        "            let appearance = traits.userInterfaceStyle == .unspecified",
        "                ? UITraitCollection.current.userInterfaceStyle",
        "                : traits.userInterfaceStyle",
        "            return appearance == .dark",
        "                ? UIColor(rgb: dark) : UIColor(rgb: light)",
        "        })",
        "    }",
        "}",
        "",
        '/// Dual-voice type roles (DESIGN_SYSTEM.md "Dual-voice type contract").',
        "/// Proportional = the platform face for human questions and narrative;",
        "/// mono = Commit Mono for identifiers, commands, stages, receipts, and",
        "/// aligned evidence. Every role scales with Dynamic Type.",
        "nonisolated enum DSType {",
        "    enum Voice { case proportional, mono }",
        "",
        "    struct Role {",
        "        let voice: Voice",
        "        let sizePt: CGFloat        // reference size at default content size",
        "        let weight: Font.Weight",
        "        let textStyle: Font.TextStyle   // Dynamic Type anchor",
        "",
        "        var font: Font {",
        "            switch voice {",
        "            case .proportional:",
        "                // Honor the authority sizePt at default content size and",
        "                // scale it relative to the role's Dynamic Type anchor — the",
        "                // proportional analog of the mono .custom(size:relativeTo:)",
        "                // below. A plain .system(textStyle) discards sizePt and",
        "                // renders the platform default (body 17pt, footnote 13pt),",
        "                // breaking the declared 15pt narrative / 12pt caption sizes.",
        "                let base = UIFont.systemFont(ofSize: sizePt,",
        "                                             weight: weight.uiWeight)",
        "                return Font(UIFontMetrics(forTextStyle: textStyle.uiTextStyle)",
        "                                .scaledFont(for: base))",
        "            case .mono:",
        "                guard DSType.monoAvailable else {",
        "                    // Commit Mono is not registered this run. SwiftUI's",
        "                    // .custom miss would substitute the PROPORTIONAL system",
        "                    // default, breaking mono alignment; force the system",
        "                    // monospace face instead so the fallback stays monospaced.",
        "                    return .system(textStyle, design: .monospaced).weight(weight)",
        "                }",
        "                return .custom(DSType.monoFamily, size: sizePt,",
        "                               relativeTo: textStyle).weight(weight)",
        "            }",
        "        }",
        "    }",
        "",
        "    /// Vendored family; falls back to the system monospace face if absent.",
        '    static let monoFamily = "CommitMono"',
        "",
        "    /// True when the vendored Commit Mono face is registered this run.",
        "    /// Gates the mono fallback so an absent face degrades to the system",
        "    /// monospace design, never the proportional default .custom would pick.",
        "    static let monoAvailable = UIFont(name: monoFamily, size: 12) != nil",
        "",
    ]
    role_width = max(len(role) for role, *_ in roles)
    for role, voice, size, weight, style, job in roles:
        lines.append(
            f"    static let {role.ljust(role_width)} = "
            f"Role(voice: .{voice}, sizePt: {size}, weight: .{weight}, "
            f"textStyle: .{style})  // {job}"
        )
    lines += [
        "}",
        "",
        "private extension UIColor {",
        "    convenience init(rgb: UInt32) {",
        "        self.init(red: CGFloat((rgb >> 16) & 0xFF) / 255,",
        "                  green: CGFloat((rgb >> 8) & 0xFF) / 255,",
        "                  blue: CGFloat(rgb & 0xFF) / 255, alpha: 1)",
        "    }",
        "}",
        "",
        "// Bridges the authority's SwiftUI weight/style vocabulary to the UIKit",
        "// types UIFontMetrics needs so a proportional role's sizePt scales against",
        "// its own Dynamic Type anchor.",
        "private extension Font.Weight {",
        "    nonisolated var uiWeight: UIFont.Weight {",
        "        switch self {",
        "        case .ultraLight: return .ultraLight",
        "        case .thin:       return .thin",
        "        case .light:      return .light",
        "        case .medium:     return .medium",
        "        case .semibold:   return .semibold",
        "        case .bold:       return .bold",
        "        case .heavy:      return .heavy",
        "        case .black:      return .black",
        "        default:          return .regular",
        "        }",
        "    }",
        "}",
        "",
        "private extension Font.TextStyle {",
        "    nonisolated var uiTextStyle: UIFont.TextStyle {",
        "        switch self {",
        "        case .largeTitle:  return .largeTitle",
        "        case .title:       return .title1",
        "        case .title2:      return .title2",
        "        case .title3:      return .title3",
        "        case .headline:    return .headline",
        "        case .callout:     return .callout",
        "        case .subheadline: return .subheadline",
        "        case .footnote:    return .footnote",
        "        case .caption:     return .caption1",
        "        case .caption2:    return .caption2",
        "        default:           return .body",
        "        }",
        "    }",
        "}",
        "",
    ]
    return "\n".join(lines)


def main() -> int:
    swift = generate(DESIGN_MD.read_text(encoding="utf-8"))
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT.write_text(swift, encoding="utf-8")
    print(f"wrote {OUTPUT.relative_to(REPO_ROOT)} ({len(swift.splitlines())} lines)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
