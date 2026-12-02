# Native collection Dynamic Type audit

## Scope

The primary Work, Builds, and Library collections were rebuilt and opened on
the iPhone 17e and iPad Pro simulators at accessibility XXL against the
populated product fixture. This is simulator evidence, not physical-device or
VoiceOver speech proof.

## Findings and disposition

| Finding | Severity | Disposition |
|---|---:|---|
| Builds retained its normal three-line title and two-line state-detail caps, so the consequence ended with an ellipsis at accessibility XXL. | P1 accessibility | Fixed. Work and Build titles plus Build state detail now remove scan limits only at accessibility sizes; normal-size density is unchanged. |
| Library’s decorative Visual thumbnail scaled with text and consumed a large part of the reading column, while the Visual title and description still had three-line caps. | P1 accessibility | Fixed. The redundant thumbnail is omitted at accessibility sizes and full Visual title/description receive the row width. Knowledge statements use the same adaptive full-text rule. |
| iPad Builds and Library repeated the selected object’s complete explanation in the narrow sidebar and adjacent detail, making one row consume most of the selection column at accessibility XXL. | P1 accessibility | Fixed. Only regular-width accessibility sidebars omit the duplicated Build state detail and Visual description; identity, state/category, metadata, and complete adjacent detail remain visible. Compact iPhone collections retain the description they need as standalone rows. |

## Evidence

- Builds at accessibility XXL
- Library at accessibility XXL
- Work detail at accessibility XXL
- iPad Builds at accessibility XXL
- iPad Library at accessibility XXL

The standard tab bar, search, Operator access, state labels, and list drill-ins
remain visible. Rows scroll normally; no text is scaled down to preserve the
normal-size layout.

## Verification

- Generic iOS Simulator build — PASS.
- Native theme and contract tests — PASS.
- `python3 tools/verify_ios_proof.py` — 86 current captures PASS.
- Direct touch, VoiceOver speech order, and physical-device interaction remain
  explicit omissions.
