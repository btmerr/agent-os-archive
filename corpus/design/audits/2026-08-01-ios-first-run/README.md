# Native first-run connection audit

## Scope

The app was launched on a standard iPhone simulator with no saved server or
agent token, then rendered again at accessibility XXL. The pass covered the
unconfigured entry gate, connection-field hierarchy, draft validation,
connection testing semantics, successful-flow destination, and dismiss rules.

## Findings and dispositions

| Finding | Severity | Evidence | Disposition |
|---|---:|---|---|
| First launch opened the full Settings surface, including disabled Automation and Brain tabs. It looked like a broken settings page instead of the one setup task required before the product can work. | P1 | Before · After | Fixed locally. First run now has a focused `Connect to Agent OS` title, a concise explanation, server and token fields, and one Connect action. Policy tabs remain available in normal Settings after configuration. |
| `Test Connection` used the last saved credentials instead of the current field drafts, so an edited address or token could produce feedback about different values. | P1 | Source-path inspection | Fixed locally. Normal Settings tests the visible drafts without persisting them; Save still persists and tests. First run removes the redundant secondary action because Connect already performs both steps. |
| The initial setup sheet could be swiped away while the app was unusable, and a successful save required a second Done action. | P2 | SwiftUI presentation inspection | Fixed locally. Interactive dismissal is disabled only while first-run configuration is incomplete, and a successful connection enters the app automatically. Ordinary Settings keeps its conventional Done control. |
| The first revision’s explanatory header consumed nearly the entire viewport at accessibility XXL. A shortened sentence still displaced the task on the largest text size. | P1 accessibility | Fresh simulator inspection | Fixed locally. The self-explanatory `Connect to Agent OS` title and field labels replace setup prose at accessibility sizes, so both required fields and the Connect path remain in the opening viewport without shrinking text. Current proof result. |

## Result

- Focused first-run connection
- Accessibility XXL connection

The initial path now behaves as a setup gate rather than a disabled version of
Settings: one goal, two inputs, one primary verb, immediate human feedback, and
automatic entry after success. The agent token remains stored in Keychain.

## Verification and limits

- Native Debug simulator build — PASS.
- Structural contracts cover focused first-run presentation, draft testing,
  incomplete-form disabling, dismissal behavior, and successful entry.
- Standard and accessibility XXL simulator renders — PASS.
- The follow-up [interaction audit](../2026-08-01-ios-first-run-interaction/)
  directly exercised URL → token focus movement, secure token entry, failed
  connection recovery, retry, successful Connect dismissal, and populated Work
  entry on a disposable simulator. Physical-device and VoiceOver speech-order
  proof remain open.
