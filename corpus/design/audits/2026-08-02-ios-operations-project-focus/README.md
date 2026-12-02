# iOS Operations project-focus audit

## Audit scope

- Surface: native iPhone Operations.
- Flow: understand the active project, change project scope, and open Settings.
- Stress state: iPhone 17 Pro Simulator at Accessibility XXL with the project
  `agent-os-native-accessibility-verification`.
- Product truth: the fixture exposes that repository through the same native
  repository-list API used by Operations.
- Reference pack: `ios/app/productivity-creation/task-flow` (provisional).

## User goal and accessibility target

A person should be able to tell which project Operations is showing, change
that scope, and reach Settings without relying on a collapsed or ambiguous
toolbar control. The project identity must remain readable with large text.

## Steps and findings

1. **Open project-scoped Operations — unhealthy before the repair.**
   SwiftUI collapsed the long, single-line project picker and Settings into an
   unlabeled ellipsis. The screen no longer showed the active project, and the
   two unrelated actions had to be discovered through overflow.

   Before: Project and Settings collapsed into overflow (image not included)

2. **Read and change project scope — healthy after the repair.**
   At accessibility sizes the project picker now occupies the content width,
   wraps the full repository name, and exposes a clear Project label. The
   picker is directly hittable and its menu offers All projects plus canonical
   repository choices.

   After: wrapping in-content Project picker (image not included)

3. **Open Settings — healthy after the repair.**
   Settings remains a persistent gear action instead of sharing hidden toolbar
   overflow. The focused UI test changed scope to All projects and then opened
   the Settings navigation successfully.

## Strengths

- The regular-size toolbar composition is unchanged.
- The accessibility composition preserves project identity instead of merely
  replacing it with an icon.
- The existing server-scoped project-selection behavior remains authoritative;
  this is a native layout repair, not a semantic fork.

## Evidence limits

- Visual and interaction evidence is from an iPhone Simulator, not a physical
  device.
- The focused test proves the accessible name, hit target, project change, and
  Settings route. VoiceOver spoken order and physical-device rendering remain
  unexercised.
- iPad was not exercised. The same accessibility-size composition applies
  there, so a later iPad simulator or device pass should confirm it remains
  appropriate at wider widths.

## Verification

- iPhone Simulator build: passed.
- Focused XCUITest
  `testAccessibilityProjectFocusDoesNotCollapseIntoToolbarOverflow`: passed.
- Native contract suite: 36 tests passed.
- The captured post-repair screenshot was inspected at original resolution.
