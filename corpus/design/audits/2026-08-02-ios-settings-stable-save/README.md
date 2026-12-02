# Native Settings stable-save repair

## Finding

Connection Settings changed the Save button to `Saved`, then silently changed
it back to an active Save button after two seconds even when neither field had
changed. The control therefore implied unsaved work that did not exist, and
its brief confirmation could expire before assistive technology reached it.

The screen now derives save state from the authoritative local values:
`SettingsStore.baseURLString` and the Keychain-backed token. Matching drafts
show a persistent green Saved status. Editing either field replaces that status
with the active Save button; restoring the stored values restores Saved. Test
Connection remains an independent action in both states.

This is a native Settings interaction change only. It does not change server,
web, push, or Work / Builds / Library semantics.

The final XXL inspection also found the decorative repository-disclosure
chevron scaling with body text and taking reading width from its label. The
symbol is now bounded while the complete label continues to scale and wrap.

## Interaction proof

The disposable Work proof fixture was exercised on the iPhone 17 Pro Simulator.
The automated pass ran at Accessibility XXL. This is Simulator evidence, not
physical-device proof.

| Control / state | Input or action | Observed effect | Resulting state |
|---|---|---|---|
| Stored Connection values | Opened Settings without editing | Green Saved status appeared; Test Connection remained enabled | No fabricated unsaved work |
| Server URL | Entered one additional character | Saved status was replaced by an active Save button | Dirty connection draft |
| Save | Activated Save | Values were stored and the connection check ran | Persistent Saved status plus the truthful connection result |
| Saved status | Waited three seconds | No elapsed-time transition occurred | Saved remained visible; Test Connection remained enabled |
| Repository disclosure | Inspected at Accessibility XXL | The complete label wrapped while its bounded chevron retained the disclosure affordance | No decorative-symbol width pressure |

## Evidence

- Edited draft exposes Save
- Saved at Accessibility XXL

## Verification

- Focused iPhone Simulator build: PASS.
- `testSettingsSaveStateTracksDraftWithoutExpiring`: PASS at Accessibility XXL.
- `python3 -m unittest tests.test_ios_contract`: PASS.
- `git diff --check`: PASS.
