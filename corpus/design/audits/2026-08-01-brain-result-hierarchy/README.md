# Brain result hierarchy

## Finding

Failed Brain turns rendered their outcome as receipt metadata: a monospace
`Result` row repeated immediately beneath the human summary. That made the
conversation read like an event log and obscured the useful failure reason.
The web command center used the same `Result:` prefix inside its compact facts
line.

The visual review also caught an older iPhone Work collection capture whose
row had been recorded during an unstable search-layout frame. The live
simulator no longer reproduced the overlap, so the capture—not the current
screen—was stale.

## Repair

- Native and web Brain keep the structured result value, but present it as
  ordinary secondary conversation text without an implementation-like field
  label or receipt typography.
- State, consequence, exact detail, and failure color retain their distinct
  roles; no result data is dropped.
- The iPhone Work collection was recaptured after the layout settled, showing
  the search field and first row as separate regions.

## Evidence

- Native Brain shows the
  concrete failure reason as readable supporting text.
- Native Work shows the repaired
  current search/list composition.
- The generic iPhone simulator build succeeds.
- The command-center browser harness passes after the shared result hierarchy
  change.
- Focused Brain/native contract tests cover the retained result field and the
  removal of receipt-style presentation.

The captures are iOS Simulator evidence. Direct touch and VoiceOver speech
order remain outside this locked-host pass.
