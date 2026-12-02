# Command-center History navigation audit

## Outcome

History + lineage is now a working focused destination in the desktop and
compact command center. The collection uses human titles and localized dates;
keyboard activation opens story-first mission detail with collapsed technical
evidence and an accessible provenance list.

## Finding and disposition

| Priority | Finding | Disposition |
|---:|---|---|
| P1 | `History + lineage`, `Graph explorer`, and `Scoreboard + system` were still wired to the retired page shell. Requests completed, but the command center kept their panels hidden. | Fixed. The launchers now use the existing focused-panel or System navigation paths. History explicitly loads on entry; Graph enters its real view; Scoreboard and System details refresh in place. |
| P1 | Selecting a History result loaded detail and lineage but left both panels inactive, so the interaction produced no visible result. | Fixed. Focused History owns its collection, detail, and lineage panels as one workflow; compact detail opens as the existing full-screen overlay. |
| P1 | History cards nested an interactive graph-node button inside another keyboard-activated control. Both actions targeted the same Mission. | Fixed. The row has one interaction and one focus stop; the human Mission title remains primary. Technical identity stays in detail. |
| P2 | History rows, story entries, and detail metadata printed raw ISO timestamps, unlike native History. | Fixed. Visible times are localized while semantic `<time datetime>` values preserve exact machine time. |
| P2 | Compact History left the Missions panel underneath the focused result list and stacked a standalone Clear button below search. | Fixed. Focused legacy destinations hide Missions, and Search plus Clear share one conventional row at compact width. |
| P2 | History rows were keyboard- and pointer-activated but had no visible disclosure on touch screens, so a settled record could read as static output. | Fixed. Each one-control row now carries a quiet `View` affordance while keeping its single focus stop and human title-first hierarchy. |
| P2 | A missing pull-request URL was coerced to the relative URL `/undefined`, so History detail rendered a `Draft PR` label with an empty link value. | Fixed. URL normalization now rejects null, undefined, and whitespace-only inputs before parsing; unavailable link metadata is omitted instead of displayed as a broken field. |

## Current evidence

- Desktop History list
- Desktop History detail
- Compact History list
- Compact History detail
- [Browser observations](../../../../docs/design/command-center-proof/observations.json)

The production command-center harness activates History through the visible
launcher, verifies the row has no nested control, opens it with Enter, checks
story-first ordering, confirms technical evidence stays collapsed, confirms
the provenance list is visible, requires the visible `View` affordance, and
rejects horizontal overflow at both viewports.

## Verification

- `python3 tools/verify_command_center_browser.py` — PASS.
- `python3 -m unittest tests.test_history tests.test_command_center tests.test_panel_parity` — PASS.
- `node --check agentos/web/app.js` — PASS.
