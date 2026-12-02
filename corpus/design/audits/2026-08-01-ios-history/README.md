# Native History list audit

## Outcome

History now uses a standard title-first native row: a readable two-line outcome,
canonical settled state, project and relative time, and a disclosure affordance.
Internal mission IDs remain in detail rather than occupying every list row.
Both populated and unavailable states are current simulator proof.

## Before

Populated History before

- Superseded work rendered as `Cancelled` because the row ignored the canonical
  displayed state.
- Every row exposed the same truncated `M-HISTOR` prefix, which distinguished
  nothing and displaced the human outcome.
- The compact mission projection’s flat repository field was ignored, so the
  project disappeared.
- Human titles used the machine/mono voice and clipped to one line.
- `loaded 3 of 3` and `All 3 recorded missions loaded` repeated pagination
  implementation detail around a three-item list.

## After

Current populated History

- Merged, Superseded, and Failed use the shared displayed-state vocabulary.
- Their status chips now use semantic SF Symbols instead of typographic
  dot/cross substitutes.
- Two-line SF titles are the primary scan target.
- Project and relative time remain secondary metadata.
- A chevron communicates that each row opens detail.
- Pagination UI appears only when there is more work, an error, or an active
  load.

At accessibility XXL, the earlier two-line row cap still cut every outcome
with an ellipsis and squeezed state plus project/time into one horizontal line.
Large-text rows now show the complete outcome and stack the bounded state badge
above wrapping project/time metadata. The disclosure chevron remains visible
without growing into the reading column.

Current accessibility XXL History

A later proof review found that the saved unavailable-state artifact still
showed an older `event stream:` transport prefix even though the current store
had already replaced that text with collection-specific recovery copy. The
fixture was rerun with the missions route omitted and the artifact was replaced;
the current screen says the missions could not be loaded and keeps Update plus
Try Again guidance.

Current unavailable state
retains the actionable Try Again recovery without claiming the history is
empty.

## Verification

- Generic iOS Simulator build — PASS.
- `python3 tools/verify_ios_proof.py` — 81 current captures PASS.
- `python3 -m unittest tests.test_ios_theme tests.test_ios_contract` — 73 PASS.
