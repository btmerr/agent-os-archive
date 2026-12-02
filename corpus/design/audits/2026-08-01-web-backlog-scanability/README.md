# Web Backlog scanability audit

## Outcome

Desktop and compact Backlog now use the same scan-first information hierarchy
as native iPhone: creation is a focused `New idea` task, each queued Idea is a
collapsed summary row, and complete actions live behind that row's `View`
disclosure. Compact Backlog no longer repeats the global All Functions launcher
beneath the collection; those legacy tools remain available under System.

## Finding and disposition

| Priority | Finding | Disposition |
|---:|---|---|
| P1 | Every queued Idea rendered its full title, repository, tags, actor, timestamp, Start planning button, Planning options, and More actions. Two Ideas consumed most of an iPhone viewport even after creation moved into a sheet. | Fixed. Collapsed rows show a two-line title and quiet repository/creator metadata in at most 140 px. `View` opens tags, Start planning, expert engine options, and history-preserving retirement. |
| P2 | Compact Backlog revealed All Functions immediately after the shortened list, duplicating New idea and mixing planning/system tools into the focused collection. | Fixed. Compact focused destinations keep their own controls and bottom navigation; All Functions is visible only from System. Desktop retains its existing operator launcher. |
| P1 | `Planning options` and `More actions` were real disclosures, but their flex layout removed the browser's native marker and left both controls looking like inert labels. | Fixed. Each summary now names its action and state explicitly: Show/Hide planning options and Show/Hide more actions. The harness exercises and asserts both states. |

## Current evidence

- Desktop Backlog list
- Compact Backlog list
- Desktop Idea detail
- Compact Idea detail
- [Browser observations](../../../../docs/design/command-center-proof/observations.json)

The browser harness proves both viewports start with every row collapsed, each
collapsed row stays within 140 px, the full action detail opens, expert planning
options remain reachable and collapsed by default, required retirement reason
and successful removal still work, New idea focus/validation/recovery remain
intact, and neither Backlog viewport overflows horizontally. The proof also
requires explicit collapsed and expanded copy for both secondary disclosures.

## Verification

- `python3 tools/verify_command_center_browser.py` — PASS.
- `python3 -m unittest tests.test_command_center` — 16 PASS.
