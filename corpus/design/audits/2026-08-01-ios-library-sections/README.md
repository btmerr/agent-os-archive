# Native Library section audit

## Outcome

Library now renders only categories that contain results. A Knowledge result is
no longer preceded by a large “No accepted Visuals yet” card; a standard
content-unavailable state appears only when the entire Library is empty.

## Finding and disposition

| Priority | Finding | Disposition |
|---:|---|---|
| P2 | Empty category sections consumed the first viewport even when another category held useful content, making a sparse Library look emptier than it was. | Fixed on compact and regular-width native layouts. Search still uses the system no-results state. |

## Current evidence

- iPhone Library
- iPad Library split workspace

The iPad image was recaptured after the audit found that the prior artifact
contained only the simulator status and home chrome over a blank app window.
The current image shows the loaded Knowledge selection, persistent sidebar,
Operator access, and older-content action. The proof verifier now rejects the
same near-empty capture shape instead of accepting dimensions and a digest as
sufficient evidence.

## Verification

- Generic iOS Simulator build — PASS.
- `python3 tools/verify_ios_proof.py` — 78 current captures PASS.
- `python3 -m unittest tests.test_ios_theme tests.test_ios_contract` — 74 PASS.
