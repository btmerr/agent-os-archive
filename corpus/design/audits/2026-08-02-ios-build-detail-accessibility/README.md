# iOS Build Detail requested-outcome audit

## Audit scope

- Surface: native iPhone Builds → Couldn’t finish → Build Detail.
- Flow: understand the failure, reach recovery guidance, inspect the requested
  outcome, and retain the compact disclosure at standard text sizes.
- Stress state: iPhone 17 Pro Simulator at Accessibility XXL.
- Product truth: the visual harness serves a canonical Couldn’t finish Build,
  recovery guidance, source Work, requested outcome, and intent trace.
- Reference pack: `ios/app/productivity-creation/task-flow` (provisional).

## User goal and accessibility target

Someone recovering a failed Build must be able to read the owner-approved
outcome without deciphering a truncated sentence or opening a redundant second
screen. Standard text sizes should retain the compact scan-and-disclose flow.

## Steps and findings

1. **Open the failed Build — healthy.** The screen leads with the Build title,
   Couldn’t finish state, consequence, and project. Native navigation and the
   large-text reading order remain intact.

2. **Reach recovery guidance — healthy.** One scroll reveals the exact failure
   reason, recovery recommendation, and the working `View source Work` action.

3. **Read the requested outcome — broken before the repair.** Build Detail
   applied its normal five-line cap at Accessibility XXL. The owner-approved
   sentence ended in an ellipsis and the large `Read full outcome` row forced a
   second navigation step merely to finish the sentence.

   Before: requested outcome truncates and adds a disclosure (image not included)

4. **Read the requested outcome — healthy after the repair.** Accessibility
   sizes now expand the text to its complete height and omit the redundant
   disclosure row. The next supporting section follows naturally after the
   complete sentence.

   After: complete requested outcome is readable inline (image not included)

5. **Read at standard Large text — healthy.** The compact five-line preview and
   `Read full outcome` navigation remain available. The focused interaction
   test opens that destination and observes the complete owner-approved text.

## Strengths

- The authoritative Build projection, outcome wording, state, recovery, and
  source-Work action are unchanged.
- The layout follows Dynamic Type rather than guessing from device width.
- Accessibility users lose an unnecessary navigation step; standard users keep
  the existing compact hierarchy.
- The full outcome remains selectable in its dedicated view at standard sizes.

## Remaining risks and opportunities

- Very long outcomes can span several screens at Accessibility XXL. That is an
  expected readable scroll, not truncation; future content design should still
  keep owner-approved outcomes concise where possible.
- VoiceOver should confirm that section context and the full sentence are
  announced together without an obsolete disclosure hint.

## Evidence limits

- Evidence is from an iPhone Simulator, not a physical device.
- XCUITest proves navigation, recovery-action reachability, complete inline
  text at Accessibility XXL, disclosure removal, and standard-size disclosure
  behavior. VoiceOver spoken order remains unexercised.
- iPad was not exercised because its regular-width workspace already gives
  Build Detail a larger reading column and the defect was a compact iPhone
  line-limit policy.
- The repository-wide current native-proof digest remains pending regeneration
  after the stacked iOS branches land; older captures were not relabeled.

## Verification

- Focused XCUITest
  `testFailedBuildRecoveryReflowsAtAccessibilitySize`: passed at Accessibility
  XXL with complete requested outcome and no redundant disclosure.
- Focused XCUITest
  `testFailedBuildKeepsOutcomeDisclosureAtStandardSize`: passed at default
  Large, including the dedicated full-outcome destination.
- The two focused tests also passed together on a default-Large simulator; the
  accessibility test applies its exact content-size category at app launch.
- iOS API and decision-card contracts: 45 tests passed.
- Swift compilation passed within both focused simulator runs.
- `git diff --check`: passed.
- Before and after screenshots were inspected at original resolution.
