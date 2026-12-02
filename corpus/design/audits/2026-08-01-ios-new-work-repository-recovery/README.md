# Native New Work repository recovery

## Finding

New Work treated every empty repository list as a durable setup problem. The
sheet could open while the shared refresh was still running, a failed
repository request was swallowed as an empty result, and the only guidance was
an inert sentence telling the owner to find Operator settings. Add stayed
disabled with no retry or direct route forward. A mutation that happened during
an existing refresh could also have its follow-up refresh dropped, leaving a
success message beside stale repository state.

## Repair

- Repository loading now has explicit not-yet-loaded, loaded, and failed state.
  New Work renders a progress row while the first request is active, a retryable
  error when it fails, and the true empty state only after a successful empty
  response.
- The empty state exposes `Link a Repository` in the sheet. It opens Settings
  at the repository controls, expands the GitHub picker, and loads available
  repositories immediately. Connection recovery uses the same in-context
  Settings route.
- The Work draft remains local to the original sheet while Settings is
  presented. When the repository registry changes, New Work selects the active
  repository or first available repository and enables Add without requiring
  the owner to retype the draft.
- Shared refreshes now coalesce a refresh requested during an active request
  instead of discarding it. Repository-link success therefore returns only
  after the current refresh and the required follow-up refresh have settled.
- The disposable fixture now supports available, empty, and unavailable
  repository registries plus GitHub discovery and link success.
- The empty-registry artifact was recaptured from the current bundle after an
  older image preserved a displaced Form position. The current proof includes
  the sheet title, Cancel, disabled Add, complete retained draft, and local
  repository recovery in one settled frame.

## Evidence

- Actionable empty state
- Repository link result
- Accessibility XXL form

The simulator launched New Work with a populated draft against a successful
empty registry, followed the same Settings presentation binding used by `Link
a Repository`, loaded `btmerr/ANOTHER-REPOSITORY`, POSTed the repository link, and observed
the refreshed `ANOTHER-REPOSITORY` registry plus the fixture receipt. Focused native
contracts and the generic simulator build pass.

## Explicit omissions

The locked host prevented a literal finger tap on `Link a Repository`, the
picker, and Done. The simulator proof rig invoked those production async
actions and captured the resulting screens and server receipt; source contracts
bind the visible controls to those actions. This is simulator evidence, not
physical-device or VoiceOver proof.
