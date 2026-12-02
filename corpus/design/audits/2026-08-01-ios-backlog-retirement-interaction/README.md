# Native Backlog retirement interaction audit

## Scope

This pass exercised the complete Idea-retirement journey in the current native
Debug build on a disposable iPhone 17e simulator running iOS 26.5. The app used
the local Work visual fixture at `127.0.0.1:8767`; the fixture failed the first
retirement request and accepted the retry. No live Agent OS graph was read or
mutated.

## Walkthrough

1. Open a queued Idea as a pushed detail. The complete Idea, project context,
   primary planning action, back navigation, and object-level overflow remain
   visible. Idea detail
2. Open the overflow menu. The destructive action is named for its effect and
   remains secondary to `Plan Idea`. Actions menu
3. Choose `Remove from Backlog`. The confirmation names the affected object,
   explains that history remains, and disables `Remove` until a reason exists.
   Required reason
4. Cancel once, reopen the same path, and enter a reason. The detail survives
   cancellation and the destructive action becomes enabled only after useful
   input. Ready to remove
5. Submit against a forced service failure. The confirmation returns with the
   service error and exact reason preserved, keeping the retry local and
   avoiding re-entry. Recoverable failure
6. Retry without editing. The fixture records the same reason on both attempts,
   the detail dismisses after success, the retired Idea leaves the active list,
   and the Backlog reports the result beside its normal empty-state action.
   Retired Backlog

## Findings and dispositions

| Finding | Severity | Disposition |
|---|---:|---|
| Selecting `Remove from Backlog` dismissed the menu but did not present the confirmation because the alert was attached outside the pushed detail destination. | P1 | Fixed by attaching the alert to the Idea detail that owns the menu. |
| Selecting `Remove` dismissed the alert but never sent the request because the alert binding cleared the target before the asynchronous action read it. | P1 | Fixed by separating confirmation visibility from the retained Idea target. The target now survives automatic alert dismissal and is cleared only by cancellation or the action lifecycle. |
| The local fixture and native checks could render the controls but could not prove cancellation, validation, failure recovery, retry, or the resulting list state. | Proof gap | Added deterministic success, failure, and fail-once retirement responses plus a focused native UI test that performs the complete path. |

## UX assessment

The repaired flow uses a conventional iOS object-detail pattern: a quiet
overflow menu, a clearly destructive verb, a consequence-bearing confirmation,
required context before submission, and an in-place retry. Cancellation is
reversible, failure preserves work, and success returns to the collection with
both a receipt and the next useful action. The destructive control does not
compete with planning on every Backlog row.

## Accessibility and evidence limits

- XCTest UI automation exercised the labeled overflow action, destructive menu
  item, alert, reason field, disabled/enabled state, Cancel, retry, result copy,
  and empty-state action through the simulator accessibility tree.
- VoiceOver speech order and gestures were not exercised. The controls and
  state changes are exposed to accessibility automation, but this is not a
  VoiceOver usability claim.
- Screenshots are unaltered current-run simulator captures. They are not
  physical-device proof.
- The fixture used a disposable Idea and token-free local transport. Live graph
  history, physical-device networking, and production authentication remain
  outside this pass.
