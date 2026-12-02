# iOS Mission Detail reflow audit

## Audit scope

- Surface: native iPhone Operator → History → Mission Detail.
- Flow: open a settled Mission, orient in its detail, inspect the fallback
  event timeline, and return to History.
- Stress state: iPhone 17 Pro Simulator at Accessibility XXL.
- Product truth: the visual harness serves one settled Mission and its recorded
  events through the native collection and detail API routes.
- Reference pack: `ios/app/productivity-creation/task-flow` (provisional).

## User goal and accessibility target

Mission Detail must remain navigable and readable at the largest supported
text sizes. The navigation affordance, event kind, and human-readable event
summary must not compete for the same fixed horizontal space.

## Steps and findings

1. **Open History and choose a Mission — healthy.** The settled Mission row
   opens inside the existing Operator navigation stack using the source-bound
   fixture introduced in the preceding History repair.

2. **Orient in Mission Detail — broken before the repair.** The custom header
   enlarged its Back label but kept fixed balancing space. At Accessibility
   XXL the chevron clipped against the screen edge and `MISSION` competed with
   the back affordance.

3. **Orient in Mission Detail — healthy after the repair.** The screen now
   uses the system navigation bar, its native back control, and the concise
   title `Mission`. The app no longer maintains a second header implementation
   for this detail screen.

4. **Inspect the recorded event — broken before the repair.** The fallback
   timeline reserved 17 scaled monospaced cells for time and event kind. The
   event kind truncated and the human-readable summary had no visible width.

5. **Inspect the recorded event — healthy after the repair.** At accessibility
   sizes each event recomposes into full-width time, kind, and summary rows.
   Standard sizes retain the denser three-column timeline. The focused test
   scrolls to the event and observes both `verification.completed` and its
   complete summary.

Before: clipped custom header and missing event summary (image not included)

After: native navigation and readable full-width event (image not included)

## Strengths

- Mission identity, state, actions, API data, and event wording are unchanged.
- Native navigation removes custom layout arithmetic and preserves a familiar
  return path.
- The event summary, which explains the consequence of the event, is no longer
  sacrificed to operator metadata.
- Dynamic Type drives the layout change directly; there is no device-width or
  text-length guess.

## Remaining risks and opportunities

- The monospaced event kind remains intentionally technical and can wrap across
  a long token. A later Mission-language pass could add a human-readable label
  while retaining the exact kind as disclosed metadata.
- The rest of Mission Detail still uses the transitional operator typography.
  This slice fixes loss of information without broadening into a visual-system
  migration.

## Evidence limits

- Evidence is from an iPhone Simulator, not a physical device.
- XCUITest proves open, back, event-kind visibility, and complete-summary
  visibility. VoiceOver spoken order and return-focus placement remain
  unexercised.
- iPad was not exercised because the defect and repair are tied to the compact
  iPhone Accessibility XXL composition.
- The repository-wide current native-proof digest is already stale across the
  stacked, not-yet-merged iOS branches. It must be regenerated once the stack
  lands; this focused source-bound audit does not relabel older captures.

## Verification

- Focused XCUITest
  `testHistoryMissionOpensInsideOperatorNavigation`: passed at default Large
  and Accessibility XXL, including native back navigation.
- Focused XCUITest
  `testMissionDetailTimelineReflowsAtAccessibilitySize`: passed at
  Accessibility XXL, including event kind and complete summary.
- iOS API and decision-card contracts: 45 tests passed.
- Swift compilation occurred as part of the focused simulator test run.
- `git diff --check`: passed.
- Both composite screenshots were inspected at original resolution.
