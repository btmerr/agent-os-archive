# Native Settings hierarchy audit

## Outcome

Connection, Automation, and Brain now use the segmented section control as the
single page heading. Redundant all-caps section headings were removed, policy
enum values are formatted as human labels, and the Brain introduction describes
the full guidance/watch configuration rather than only its model.

## Findings and disposition

| Priority | Finding | Disposition |
|---:|---|---|
| P2 | Every selected Settings segment immediately repeated itself as a large all-caps section heading, spending the first viewport on duplicate hierarchy. | Fixed. Content begins with its instruction or first field. |
| P2 | Enum controls exposed raw lowercase policy values such as `fast`, `interactive`, and `ask all`. | Fixed. Menus, selected values, and accessibility values use title-cased human labels while API values remain unchanged. |
| P2 | The Brain introduction said the section only chose a model even though it also controls availability, mode, provider, effort, and autonomy. | Fixed. The introduction now describes guidance and run watching. |
| P1 proof | A saved Connection screenshot predated the current title-cased action code even though the bundle source digest was current. | Corrected. Connection, Automation, and Brain Settings were re-rendered from the current simulator build before this review. |
| P1 proof | Later Automation and Brain screenshots were visually clipped and omitted part of the page title or section picker, even though the current build rendered correctly. | Corrected. Both artifacts were replaced with settled current-build captures that show the complete title and all three Settings sections. |
| P1 proof | The unavailable-state Automation and Brain artifacts still showed retired all-caps section headings even though the current hierarchy had removed them. | Corrected with a fresh fixture run that withheld the policy route. Both recovery frames now show the segmented selection, one useful introduction, the unavailable message, and Try Again—without repeating the section name. |
| P1 proof | The saved Connection-error frame had inherited a transient restored view position that hid both `Settings` and the section picker, making the recovery screen look structurally broken. | Corrected from a clean simulator install. The same missing-route response now remains visible below the stable title, three-section picker, connection controls, and repository disclosure. No product-code change was needed. |
| P1 accessibility | At accessibility XXL, the adaptive menu repeated a huge `Settings section` label and every policy page put a large introduction before its first control. | Fixed. The menu keeps its accessibility label without duplicate visible copy, and policy rows lead directly with the first labeled control at accessibility sizes. Normal sizes retain the useful introduction. |
| P1 accessibility | Policy value menus and the repository disclosure used fixed 14–15 point labels, leaving the actual controls tiny beside correctly scaled headings and help at accessibility XXL. The enum value could also shrink to 70% instead of wrapping. | Fixed. Interactive labels now use scalable semantic body type, policy values may wrap at accessibility sizes, and text scaling is never reduced to preserve one line. |
| P2 | The inline GitHub repository disclosure looked like inert bold text and did not announce whether its content was open. | Fixed. The full-width action now uses the familiar right/down disclosure affordance and exposes Collapsed/Expanded state plus a purpose hint to assistive technology. |

## Current evidence

- Connection
- Automation
- Brain
- Accessibility XXL

## Verification

- Generic iOS Simulator build — PASS.
- `python3 tools/verify_ios_proof.py` — 78 current captures PASS.
- `python3 -m unittest tests.test_ios_theme tests.test_ios_contract` — 84 PASS.
