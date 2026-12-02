# Backlog retirement parity

## Finding

The append-only Idea lifecycle and both API surfaces already supported
retirement, but the native and web Backlog interfaces exposed only planning.
An obsolete Idea therefore had no visible exit from the active Backlog even
though the product could preserve it in history. Native also reported a
successful plan with the sentence-fragment `planning started.`

## Repair

- Added a conventional object-level actions menu to the pushed iOS Idea detail.
  `Remove from Backlog` is destructive, asks for a non-empty reason, and
  explains that the Idea remains in history; it never presents retirement as
  deletion or adds a destructive control to every list row.
- A failed native request reopens the confirmation with the entered reason and
  service error preserved so recovery does not require retyping.
- Added a quiet `More actions` disclosure to each web row. Retirement requires
  a trimmed reason, keeps the input and an inline error on failure, removes the
  row after success, and reports `Idea removed from Backlog.`
- Kept `Plan idea` / `Start planning` as the clear primary row action and
  corrected the native success sentence to `Planning started.`

## Evidence

- Populated iPhone Backlog
  shows the live list-first surface, search, and conventional drill-in rows;
  Idea detail
  shows the object-level action menu without mutating production data.
- The follow-up [native interaction audit](../2026-08-01-ios-backlog-retirement-interaction/)
  directly exercises the menu, required reason, cancellation, recoverable
  failure, preserved retry context, successful removal, receipt, and resulting
  empty state against a disposable fixture Idea.
- Desktop Backlog and
  compact Backlog show
  the list-first hierarchy and quiet action disclosure at both breakpoints.
- `python3 tools/verify_command_center_browser.py` exercises whitespace-only
  reason validation, a successful retirement request, receipt copy, and the
  resulting row-count change at 1440 × 900 and 390 × 844.
- Focused native and web contracts bind the controls to
  `/api/agent/v1/backlog/{id}/retire` and `/api/v1/backlog/{id}/retire`.

The native screenshots and UI automation are iOS Simulator evidence, not
physical-device or VoiceOver proof. The interaction pass retired only a
disposable fixture Idea and did not mutate the live graph.
