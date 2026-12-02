# Library truncation and older-content recovery

## Finding

The Library API truthfully reported `pagination.truncated`, but native iOS and
web discarded that field. A Library with more than 50 Knowledge records looked
complete, and there was no path to the older half of the API’s bounded
100-record collection.

## Repair

- iPhone and iPad show a standard `Load older Knowledge` row only when the
  response is truncated, with the visible count explained in the footer.
- Web uses the same product label and requests the API’s existing 100-record
  upper bound.
- Loading replaces the bounded newest page rather than manufacturing client
  pagination, so server ordering and provenance remain authoritative.
- A failed expansion preserves the current Library and changes the control to
  an explicit retry; it never clears already loaded Knowledge or Visuals.
- If the 100-record response is still truncated, both clients say that only
  the 100 most recent Knowledge records are shown instead of implying the
  Library is complete.

## Evidence

- iPhone Library shows the
  conventional row and truthful singular count.
- iPad Library keeps the same
  path in the persistent sidebar while Knowledge detail remains selected.
- The desktop/compact Work browser harness clicks `Load older Knowledge`,
  observes the additional record and removal of the completed control, then
  separately forces a 503 and verifies that current content and retry remain.

The first simulator capture exposed a literal `(pagination.returned)` string;
visual inspection caught it, the Swift interpolation was corrected, and both
form factors were rebuilt and recaptured.

## Explicit omissions

The locked host prevented a direct native touch on the load row. Native source
contracts, a successful simulator build, and both rendered form factors cover
the control and states; browser interaction covers success plus recovery. This
slice intentionally respects the existing API’s 100-record product bound
rather than introducing a new cursor contract.
