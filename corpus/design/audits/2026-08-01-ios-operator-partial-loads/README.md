# Native Operator partial-load audit

## Outcome

Backlog, decision, and planning-activity reads now keep independent loading,
success, and failure state. One failed endpoint can no longer masquerade as an
empty collection just because another part of the global refresh succeeded.

## Findings and disposition

| Priority | Finding | Disposition |
|---:|---|---|
| P1 | A failed Backlog request rendered the affirmative “No ideas yet” state. | Fixed with initial loading, failed-read recovery, and retained-content warning states. |
| P1 | Failed decision and job requests silently removed Needs You and planning activity while healthy missions continued to render. | Fixed with section-local errors, one non-duplicated refresh action, and successful mission content preserved below. |
| P2 | Retry and Dismiss planning actions ignored their returned outcome, so a failed POST left the row unchanged with no explanation. | Fixed with title-cased actions and row-local success/info/failure feedback; the failed retry path is fixture-exercised. |
| P2 | The original planning failure was forced into one tiny monospaced line, while a failed recovery was labeled only `Action failed`. | Fixed. The original problem uses readable supporting type and wraps to three lines at standard sizes or fully at accessibility sizes; recovery feedback identifies Retry or Dismiss directly. |

## Current evidence

- Backlog unavailable
- Operations partial load
- Failed planning retry

The fixture withholds each native endpoint independently. `Try Again` calls the
existing coalesced refresh, which refetches all three collections; successful
responses clear only their own error and replace their own rows, while failures
preserve prior rows. The retry-failure fixture records the actual native POST
and renders the returned failure separately from the original planning error.
The fresh capture shows both complete sentences without clipping or generic
action terminology.
The proof uses a DEBUG launch binding because direct touch activation remains
unrecorded on the locked host; it is simulator behavior, not physical-device
interaction proof.

## Verification

- Generic iOS Simulator build — PASS.
- `python3 tools/verify_ios_proof.py` — 78 current captures PASS.
- `python3 -m unittest tests.test_ios_theme tests.test_ios_contract` — PASS.
