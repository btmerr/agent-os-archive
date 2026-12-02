# iOS History mission-navigation audit

## Audit scope

- Surface: native iPhone Operator → History → Mission Detail.
- Flow: open a settled mission, inspect its recorded detail, and return to
  History.
- Stress state: iPhone 17 Pro Simulator at Accessibility XXL.
- Product truth: the visual harness exposes a settled mission through the
  native mission collection and detail API routes.
- Reference pack: `ios/app/productivity-creation/task-flow` (provisional).

## User goal and accessibility target

A History row that looks tappable must open its durable Mission record inside
the existing Operator navigation. The user must also have a reliable route back
to the same History list.

## Steps and findings

1. **Open History — healthy.** Three settled missions load with status and
   repository context, and their rows expose button semantics.

2. **Tap a mission — broken before the repair.** The row accepted the tap but
   remained on History. Its value-based link tried to push a mission `String`
   into the parent navigation stack, whose bound path accepts only
   `OperatorDestination` values.

   Before: the tapped mission remains in History (image not included)

3. **Open Mission Detail — healthy after the repair.** Each History row now
   owns its concrete `MissionDetailView` destination, so it works both in
   History's standalone stack and inside the Operator stack.

   After: the settled mission opens (image not included)

4. **Return to History — healthy after the repair.** The focused interaction
   test used the Mission detail back control and observed the History
   navigation bar again.

## Strengths

- The repair changes only navigation composition; mission identity, state, and
  API semantics remain unchanged.
- The row remains a standard SwiftUI `NavigationLink` with a native hit target.
- The same source now behaves consistently whether History owns its stack or is
  hosted by Operator.

## Follow-up findings

- The newly reachable Mission Detail reveals a separate Accessibility XXL
  layout issue: its transitional header strip crowds the Back label and the
  mission ID rail. That belongs in the next Mission Detail reflow slice rather
  than expanding this navigation repair.

## Evidence limits

- Evidence is from an iPhone Simulator, not a physical device.
- The focused test proves open, detail arrival, and back navigation. VoiceOver
  spoken order and return-focus placement remain unexercised.
- iPad was not exercised.

## Verification

- Focused XCUITest
  `testHistoryMissionOpensInsideOperatorNavigation`: passed.
- Native contract suite: 36 tests passed.
- Visual-harness fixture compilation: passed.
- Both saved screenshots were inspected at original resolution.
