# iOS Build-state hierarchy review

## Problem found

The canonical six-state contract existed, but native visual proof covered only
Needs You and Ready to review in detail. Exercising Building, Finished, Couldn’t
finish, and Stopped exposed two state-specific priority inversions:

- a failed Build put recovery after requested outcome, intent trace, progress,
  and proof;
- a finished Build put its recorded result after the same supporting history.

Those orders make the first screen answer the past before the owner’s current
question: “what happened, and what do I do now?”

## Repair

- Couldn’t finish now places the recorded recovery reason and next step directly
  beneath the state header.
- Finished now places the recorded result directly beneath the state header.
- Needs You keeps its decision action first; Ready to review keeps the guarded
  delivered-change action first; Building and Stopped retain requested outcome,
  progress, and proof without inventing an action.
- The native fixture now serves all six canonical states with truthful pagination
  and state-consistent detail records.

## Proof

- `iphone-builds-six-states.png`
- `iphone-build-building.png`
- `iphone-build-detail.png` (Needs you)
- `iphone-build-result.png` (Ready to review)
- `iphone-build-finished.png`
- `iphone-build-could-not-finish.png`
- `iphone-build-stopped.png`
- The current six-state collection
  also proves the shared SF Symbol status treatment; Unicode placeholder glyphs
  are retired.
- `python3 -m unittest tests.test_ios_theme tests.test_ios_contract` — 83 PASS
  after rebinding the proof manifest.
- `python3 tools/verify_ios_proof.py` — 78 current captures PASS.

## Remaining boundary

The launch-bound simulator fixture verifies rendered state and navigation, not
physical-device tapping or VoiceOver speech order.
