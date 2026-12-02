# iOS Library Visual detail accessibility audit

## Audit scope

- Surface: native iPhone Library → accepted Visual detail.
- Flow: identify the source Work and Build, follow provenance back to Work,
  and understand which proof levels were reached.
- Stress state: iPhone 17 Pro Simulator at Accessibility XXL.
- Product truth: the visual harness serves accepted Visual
  `EV-VISUAL-PROOF-1` with canonical source Work, source Build, and proof.
- Reference pack: `ios/app/productivity-creation/task-flow` (provisional).

## User goal and accessibility target

Someone reviewing an accepted Visual must be able to read its sources and
proof without reconstructing words from narrow columns. Provenance should stay
secondary to the Visual while remaining directly navigable.

## Steps and findings

1. **Read proof before the repair — broken.** At Accessibility XXL, the fixed
   horizontal rows gave the icon, proof label, spacer, and status one narrow
   line. `Merged`, `Deployed`, `Verified`, `Reached`, and `Not reached` wrapped
   into fragments and letter columns.

   Before: proof labels collapse into letter columns (image not included)

2. **Find source Work and Build — healthy after the repair.** Accessibility
   sizes now use a quiet caption for the source type and give the source title
   the full remaining row width. Both titles stay readable and retain native
   disclosure indicators.

   After: source type and title form a readable hierarchy (image not included)

3. **Open source Work — healthy after the repair.** The large-text interaction
   test taps `Research/backfill quality mode`, observes the native Work
   destination and exact title, then returns to the same Visual.

4. **Read proof — healthy after the repair.** Accessibility sizes stack each
   proof label and status while keeping its status symbol. VoiceOver receives
   one explicit phrase per row, such as `Deployed, Not reached`.

   After: full proof labels and statuses remain readable (image not included)

5. **Use source links at standard text — healthy.** The existing compact
   `LabeledContent` layout remains unchanged. A focused test opens both the
   canonical Work and Build destinations and observes their exact titles.

## Strengths

- Visual identity, acceptance state, proof truth, and provenance destinations
  remain server-owned and unchanged.
- The repair follows Dynamic Type rather than device-width guesses.
- Normal text keeps the compact native layout; accessibility text gets a
  purpose-built reading composition.
- Source links remain native `NavigationLink` controls with destination hints.

## Evidence limits and remaining opportunities

- Evidence is from an iPhone Simulator, not a physical device.
- XCUITest proves large-text reflow, readable accessibility labels, source-Work
  navigation and return, plus both source destinations at standard text.
  Spoken VoiceOver order remains unexercised.
- iPad was not exercised because this defect came from compact-width horizontal
  compression; regular-width Library still needs final device validation.
- The global native-proof digest remains intentionally stale until the stacked
  iOS branches land and can be regenerated once against their integrated head.

## Verification

- `testLibraryVisualDetailAtAccessibilitySize`: passed at Accessibility XXL.
- `testLibrarySourceLinksOpenCanonicalWorkAndBuild`: passed at default Large.
- `tests.test_ios_contract`: 36 tests passed.
- `tests.test_ios_theme`: 53 of 55 tests passed; the two known stacked-branch
  failures are global proof freshness and PR #365's pre-existing literal
  `.lineLimit(5)` source assertion. This slice did not alter either contract.
- Swift compilation passed in both focused simulator runs.
- `git diff --check`: passed.
- Before and after screenshots were inspected at original resolution.
