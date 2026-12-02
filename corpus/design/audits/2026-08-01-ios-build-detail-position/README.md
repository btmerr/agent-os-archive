# Native Build detail opening-position audit

## Outcome

Every newly opened Build detail now starts from a fresh reading session at the
top. Refreshing that same Build keeps the owner's current reading position.

## Finding and repair

| Priority | Finding | Disposition |
|---:|---|---|
| P1 | The `Couldn’t finish` fixture consistently opened partway down its detail list, collapsing the navigation bar and clipping the Build summary and `Recovery` heading. The owner could land on a recovery instruction without the object title, state, repository, or a visible way back. | Fixed. After the newly selected Build and notification/deep-link state finish loading, the detail receives a fresh per-session identity and a top default anchor. This clears another Build's restored List offset without resetting in-place pull-to-refresh. |
| P1 proof | Earlier Ready-to-review, Finished, Stopped, and failure artifacts preserved stale or displaced list positions. | Corrected. Building, Ready to review, Finished, Couldn’t finish, and Stopped were each launched from a terminated app against the same six-state fixture and recaptured from the rebuilt bundle. Every artifact includes the navigation title, back control, full summary, and the first state-specific content. |

## Current evidence

- Couldn’t finish
  opens with the complete summary followed by Recovery.
- Ready to review opens with
  the complete summary followed by the guarded result action.
- Building,
  Finished, and
  Stopped likewise open at
  the summary rather than inheriting another Build's reading position.

## Verification

- Generic iOS Simulator build — PASS.
- `python3 -m unittest tests.test_ios_theme.ResidualParityTest tests.test_ios_contract`
  — 65 PASS.
- Simulator evidence only; no physical-device claim is made.
