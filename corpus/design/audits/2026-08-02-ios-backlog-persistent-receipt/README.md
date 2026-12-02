# Native Backlog persistent-receipt repair

## Finding

The Backlog deleted `Idea queued.` and `Planning started.` receipts after an
arbitrary three-second delay. At Accessibility XXL the receipt can take more
than one line, and a VoiceOver user may still be reading it when the timer
removes it. The disappearance also left no control for deciding when the
feedback was no longer useful.

The receipt now persists in the Backlog until the person dismisses it. It uses
a semantic success symbol and a 44-point `Dismiss` action. Accessibility sizes
stack the action below the message so neither is compressed.

## Simulator interaction proof

The disposable Work proof fixture was used on the iPhone 17 Pro Simulator at
Accessibility XXL. This is Simulator evidence, not physical-device proof.

| Control | Input / action | Observed effect | Resulting state |
|---|---|---|---|
| New Idea `Add` | Entered a valid Idea and activated Add | The sheet closed, the Idea appeared at the top of Backlog, and `Idea queued.` appeared | Queued Idea plus visible persistent receipt |
| Receipt | Waited 4.5 seconds after submission | The message and Dismiss action remained visible; no elapsed-time transition occurred | Receipt still available for reading |
| `Dismiss` | Activated the visible action | Only the receipt was removed | Queued Idea remained in Backlog |

## Evidence

- Persistent receipt
- After explicit dismissal

## Verification

- Focused iPhone Simulator build: PASS.
- `test_backlog_receipts_wait_for_explicit_dismissal`: PASS.
- `git diff --check`: PASS.
