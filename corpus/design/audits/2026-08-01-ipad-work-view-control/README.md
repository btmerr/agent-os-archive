# iPad Work view-control audit

## Outcome

The Note / Canvas switch in the regular-width Work detail now uses a bounded
480-point width. It remains full-width on compact iPhone layouts, while the
iPad control reads as a conventional mode switch instead of a page-spanning
banner.

## Finding and disposition

| Priority | Finding | Disposition |
|---:|---|---|
| P2 | The two-option segmented control stretched across almost the full iPad detail column, separating its labels by hundreds of points and giving a lightweight view choice excessive visual weight. | Fixed. The existing native segmented control is retained and capped only in regular horizontal size classes. |

## Current evidence

- iPad Work split view

The selected Work, stable sidebar navigation, older-page action, Note content,
and revision status remain visible in the same rendered state. The change does
not alter the Canvas state model or persistence behavior.

## Verification

- Generic iOS Simulator build — PASS.
- `python3 tools/verify_ios_proof.py` — 78 captures PASS.
- `python3 -m unittest tests.test_ios_theme tests.test_ios_contract` — 84 PASS.
