# Command-center navigation and capture audit

## Outcome

The command center now treats the selected mission as the desktop Work Surface,
keeps Backlog and System as dedicated destinations, and opens advanced Oracle
planning in a focused dialog. Compact navigation uses five equal, natural tab
labels without pseudo-brackets or clipping. The mobile planning sheet keeps its
primary action visible while the form scrolls. Compact Backlog keeps legacy All
Functions under System instead of duplicating them beneath its own controls.
The compact Brain composer keeps goal management out of the message action row.

## Findings and disposition

| Priority | Finding | Disposition |
|---:|---|---|
| P1 | The default desktop surface stacked a large planning form and the Backlog below the selected mission, duplicating dedicated destinations and burying mission evidence. | Fixed. The default surface now contains the selected mission and All Functions; advanced planning opens in a modal task. |
| P1 | Compact bottom navigation assigned each tab 20% width plus gaps and added bracket pseudo-elements, clipping and visually corrupting labels. | Fixed. Tabs share the available width equally, use natural labels, and show selection with an inset top rule. |
| P1 | All Functions buttons changed legacy state but tried to scroll to panels hidden by the command view, so Planning jobs, Planning, and Activity could appear inert. | Fixed. Legacy launchers now focus the requested panel, while command navigation clears legacy focus. |
| P1 | The compact planning sheet initially placed Start planning below the first viewport. | Fixed. The sheet remains scrollable and its action bar is sticky; the browser harness verifies the primary action is within the viewport. |
| P1 | Compact Brain squeezed the message field, Change goal, and Send into one row, truncating the main input and making two different tasks look equivalent. | Fixed. Goal management lives beside the composer label; the message row contains only a concise input and Send. |
| P2 | The narrow desktop Director let the Delivery label wrap mid-word and used a placeholder too long for the available message field. | Fixed. Delivery now uses a stable label column, the select consumes the remaining width, and the input uses the concise `Message Brain` prompt. |
| P2 | The compact planning sheet's selected engine repeated `explicit`, clipping the value even though a named engine is already an explicit choice. | Fixed. Named choices show only engine and containment; policy-routed choices retain `auto · policy`, and the existing helper explains phase semantics. |
| P2 | Compact focused destinations appended All Functions beneath their own controls, duplicating New idea in Backlog and mixing legacy tools into primary task flows. | Fixed. All Functions remains available from the compact System destination and the desktop Work Surface. |
| P2 | The narrow desktop Director header forced its context phrase into the same shrinking line as `DIRECTOR`, making the two labels visually collide. | Fixed. The Director label and context now form a stable two-line sidebar heading; the browser harness compares their rendered bounds at both viewports. |

## Current evidence

- Desktop Work Surface
- Compact Work Surface
- Desktop planning dialog
- Compact planning sheet
- Desktop standalone Brain
- Compact standalone Brain
- Compact standing-goal editor
- [Browser observations](../../../../docs/design/command-center-proof/observations.json)

The browser harness exercised both viewports, opened advanced planning through
All Functions, verified focus entered the Idea field, verified no inline form
remained, checked the compact primary action was visible, cancelled, and
verified focus returned to its launcher. The selected planning-engine label is
also checked for concise, non-redundant copy. It also verified all five compact tabs
are visible, at least 60 pixels wide, and within the viewport. The composer
proof verifies Change goal is above the message row, Send aligns with the
input, the input retains a useful minimum width, Delivery remains on one line,
and the concise message prompt is present. It also proves the Director title
ends before its supporting context begins, rather than relying on a screenshot
alone to infer separation.

## Verification

- `python3 tools/verify_command_center_browser.py` — PASS.
- `python3 -m unittest tests.test_command_center tests.test_mobile_overflow tests.test_panel_parity` — 24 PASS.
- `node --check agentos/web/app.js` — PASS.
