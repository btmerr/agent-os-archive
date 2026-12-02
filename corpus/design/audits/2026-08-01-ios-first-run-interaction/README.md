# Native first-run interaction audit

## Scope

This pass exercised the complete unconfigured-to-Work journey in the current
native Debug build on a disposable iPhone 17e simulator running iOS 26.5. The
app used the local Work visual fixture at `127.0.0.1:8767` and the disposable
token `proof-token`; no live Agent OS graph was read or mutated.

## Walkthrough

1. Launch with no saved server or token. The sheet presents one task, two
   labeled fields, and a disabled Connect action. Empty state
2. Enter the local server URL, activate the URL field's Return action, and type
   the token. The text lands in the secure token field and Connect becomes
   enabled, proving URL → token focus movement. Focus-order result
3. Connect to an unavailable local port. The form preserves both drafts,
   presents a specific recovery message beside the action, and does not expose
   unrelated repository controls. Recoverable error
4. Replace only the server URL with the running fixture and retry. The setup
   sheet dismisses automatically and the populated Work destination appears
   without a second action or stale failure. Recovered Work

## Findings and dispositions

| Finding | Severity | Disposition |
|---|---:|---|
| Return in the server field dismissed the keyboard instead of advancing to the required token field. | P1 | Fixed with explicit SwiftUI focus state, `.next` and `.go` submit labels, URL → token movement, and Go submission when the draft is complete. Result |
| Saving a failed first-run connection made `settings.isConfigured` true and exposed repository-linking controls beneath the connection error. | P1 | Fixed. Repository management is now excluded from the focused first-run sheet, including failure states. Before · After |
| A successful Connect could dismiss into the Work screen's pre-configuration failure. Retrying after a failed URL reproduced a second stale-state variant. | P1 | Fixed. Consumer Work reloads whenever connection state changes, so success and failure recovery both resolve against the accepted client configuration. Before · After |
| The existing local visual fixture could exercise Work but not the first-run doctor round trip. | Proof gap | Fixed by adding a deterministic, read-only `/api/agent/v1/doctor` fixture response. |

## UX assessment

The repaired flow follows a conventional native setup sequence: one focused
sheet, forward keyboard actions, in-place recoverable validation, preserved
drafts, and automatic navigation to the destination after success. The error
copy is specific and actionable without turning the screen into a settings
dashboard. Field labels, the secure value, Connect state, error message, Work
row, and tab bar are all present in the captured accessibility trees.

## Accessibility and evidence limits

- Computer Use exercised the simulator's accessibility elements and Return-key
  actions; this is simulator interaction proof, not a physical-keyboard claim.
- VoiceOver speech order and gestures were not exercised. The captured AX tree
  exposes the heading, field labels/values, enabled state, error copy, Work row,
  and tab bar in a coherent order.
- Universal Clipboard itself was not exercised; entry into the secure token
  field and persistence through failure were exercised with disposable text.
- Screenshots include the simulator chrome and Computer Use pointer because
  they are unaltered current-run evidence.
- Physical-device networking, Keychain persistence across device restart, and
  APNs remain outside this pass.
