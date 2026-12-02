# Native Work workspace metadata

## Finding

Native Work detail always rendered a Workspace section. For ordinary note Work
with no canvas content, references, or accepted suggestions, the card only said
`View · Note` and `Canvas items · 0`. Neither row was actionable. After removing
the duplicated overview and repository sections, this inert metadata became the
largest remaining block below the actual constraints.

## Repair

Workspace now uses conditional disclosure. The section remains when the Work is
in Canvas mode, contains Canvas items, has references, or has accepted context.
For an ordinary empty Note workspace it is omitted entirely. No underlying
content or capability is discarded.

## Evidence

- iPhone Work detail moves
  directly from the recorded constraints into the end of the document.
- iPad Work split view preserves
  selection and uses the same concise detail hierarchy.
- The generic iOS simulator build succeeds; focused native theme and contract
  tests remain green.

The evidence is simulator-only. Direct touch and physical-device behavior are
not claimed.
