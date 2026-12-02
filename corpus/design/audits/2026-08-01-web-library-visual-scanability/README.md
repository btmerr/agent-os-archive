# Web Library Visual scanability audit

## Outcome

Accepted Visuals on desktop and compact web now behave like Library records:
the collection shows a concise accepted-result summary, and `View details`
reveals source Work, source Build, proof levels, and technical provenance. This
matches the native Library's collection/detail hierarchy and lets Knowledge
remain visible in the initial compact viewport.

## Finding and disposition

| Priority | Finding | Disposition |
|---:|---|---|
| P1 | Every accepted Visual rendered its full source and proof payload directly in the Library collection. One record consumed almost the entire first compact viewport and pushed Knowledge below the fold. | Fixed. Visuals start collapsed with accepted state, title, two-line description, and acceptance time; each summary is bounded to 220 px in the browser harness. |
| P1 | Native Library used a row/detail model while compact web treated Visual detail as permanent collection chrome. | Fixed. A keyboard-focusable native disclosure exposes the complete source/proof/provenance record without removing or fabricating evidence. |
| P2 | Proof state used decorative check/dash text symbols in addition to explicit Reached / Not reached labels. | Fixed. The redundant symbols are removed; text and semantic color carry the state. |
| P1 | Source Work and Build appeared as inert text even when the projection supplied canonical identities. | Fixed. Both are conventional, visibly styled links with 44-point targets; the harness activates source Work from the keyboard and observes its canonical route and title. |

## Current evidence

- Desktop Library overview
- Compact Library overview
- Desktop Visual detail
- Compact Visual detail
- [Browser observations](../../../../docs/design/work-web-proof/observations.json)

The production Work browser harness verifies every Visual starts collapsed,
summary height remains at or below 220 px, populated Visuals and Knowledge both
render, opening a Visual reveals its proof, full provenance remains disclosed,
source links expose the expected routes, keyboard activation opens canonical
Work, and older Knowledge pagination/recovery continues to pass at both
viewports.

## Verification

- `python3 tools/verify_work_browser.py` — PASS.
- `python3 -m unittest tests.test_work_calibration tests.test_library_api` — 43 PASS.
- `node --check agentos/web/work.js` — PASS.
