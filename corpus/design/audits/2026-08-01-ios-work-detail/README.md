# Native Work detail constraint parity

## Finding

Native Work detail presented identical constraints twice with different visual
semantics: black bullets under the projected `What must stay true` section,
then checkmarks under a native-only `Must stay true` section. The web client
already rendered the section projection once, so this was a native adapter
defect rather than a shared-product projection issue.

The first repair removed the duplication but left `circle.fill` at body size on
every projected item. At accessibility sizes those circles became dominant
objects, while standalone constraint checkmarks could still imply that a rule
had already been completed.

## Repair

The native detail adapter now normalizes section body and item text, then
suppresses only standalone constraints already represented by those projected
sections. Distinct standalone constraints still render under `Must stay true`,
so the repair removes repetition without hiding additional invariants. Both
projected items and distinct standalone constraints now use plain selectable
List rows: section grouping and dividers already provide structure, and no
success-like icon competes with the actual requirement.

## Current evidence

- iPhone Work detail shows one
  quiet constraint section followed by the distinct success condition.
- iPad Work split view preserves
  selection and detail while presenting the same de-duplicated plain rows.
- Accessibility XXL Work detail
  shows the condition hierarchy without the former oversized bullet.
- `test_work_detail_does_not_repeat_projected_constraints` guards the adapter
  behavior in the native theme contract suite.

These are simulator captures from the deterministic local Work fixture. No
physical-device or VoiceOver gesture claim is made.
