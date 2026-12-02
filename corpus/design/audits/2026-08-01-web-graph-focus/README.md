# Web graph focus and time audit

## Outcome

Graph explorer proof now exercises the real focused launcher route instead of
capturing the entire System hub scrolled down to the graph. Artifact rows,
selected detail, Backlog metadata, and History lineage also present human-local
dates while preserving exact source timestamps in the underlying records.

## Findings and disposition

| Priority | Finding | Disposition |
|---:|---|---|
| P1 | The graph screenshots showed Activity, History, Scoreboard, and System above the graph, so the evidence did not represent the focused Graph explorer control that the navigation audit claimed. | Fixed. The browser harness activates Graph explorer through its visible All Functions launcher and asserts that unrelated panels are absent. |
| P2 | Graph rows/detail, History lineage, and Backlog metadata exposed raw ISO timestamps even though settled History already used localized dates. | Fixed. All of these visible timestamps use the shared localized date/time formatter; invalid source values still remain visible rather than disappearing. |

## Current evidence

- Desktop focused graph
- Compact focused graph
- [Browser observations](../../../../docs/design/command-center-proof/observations.json)

The harness selects the first row with the keyboard, keeps selection through a
refresh, verifies the corresponding detail, verifies no sibling System panels
are visible, rejects raw fixture ISO timestamps, and retains the existing empty,
error, reduced-motion, and 1,500-row dense-state checks.

## Verification

- `python3 tools/verify_command_center_browser.py` — PASS.
- `python3 -m unittest tests.test_history tests.test_command_center tests.test_panel_parity` — 31 PASS.
- `node --check agentos/web/app.js` — PASS.
- `git diff --check` — PASS.
