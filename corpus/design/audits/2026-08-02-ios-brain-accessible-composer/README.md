# Native Brain accessibility composer audit

## Finding

On iPhone at Accessibility XXL, focusing Brain’s fixed bottom text field
combined the large composer and system keyboard into most of the viewport. The
current decision collapsed to a one-line sliver while the person was writing,
so the context they were replying to was effectively unavailable.

This was reproduced by opening the real Operator → Brain screen against the
disposable product fixture, focusing the inline editor, and inspecting both the
rendered Simulator window and accessibility tree.

## Repair

- Normal Dynamic Type sizes retain the direct inline composer.
- Accessibility sizes replace the bottom inset with the standard navigation-
  bar compose action, returning the full viewport to the conversation.
- Compose opens a dedicated native sheet with a multiline editor, Cancel and
  Send actions, and the existing delivery-timing choices.
- Cancel leaves the `SceneStorage` draft and selected timing intact. A failed
  send keeps the sheet and draft open; an accepted send clears the draft and
  dismisses the sheet.
- The toolbar action remains a 44-point target with the complete dynamic
  accessibility label and purpose hint.

## Simulator evidence

- Accessibility thread — the pending decision and following
  failure remain readable with Compose in the navigation bar and no fixed
  bottom editor.
- Dedicated composer — complete multiline input plus explicit
  delivery timing at Accessibility XXL.

The final toolbar action and delivery picker were directly activated by
XCUITest. The unchanged sheet implementation was also exercised through text
entry, Cancel, reopen, and observed draft restoration. A new end-to-end send
UI test was deliberately not retained: the driver selected the identically
labeled toolbar element behind the sheet rather than the editor. Send and
failure behavior remain covered by the existing Brain action path plus the
focused source contract; this audit does not mislabel that as a fresh direct
send proof.

## Verification and limits

- Incremental iPhone 17 Pro Simulator build — PASS.
- Focused native contract test — PASS.
- `git diff --check` — PASS.
- Physical-device and VoiceOver gesture/speech-order proof remain open.

These are iOS Simulator captures, not physical-device evidence.
