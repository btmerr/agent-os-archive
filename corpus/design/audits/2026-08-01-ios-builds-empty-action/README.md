# Native empty Builds action audit

## Outcome

An empty Builds tab is no longer a passive explanation. It now offers a
standard `View Work` action that returns to the prerequisite workflow through
the existing native tab selection.

## Finding and disposition

| Priority | Finding | Disposition |
|---:|---|---|
| P2 | “Builds created from Work will appear here” described the dependency but left the owner at a dead end. | Fixed on compact and regular-width native layouts with one contextual `View Work` action. Search no-results remains a search state rather than a creation prompt. |

## Current evidence

- iPhone empty Builds

Control flow: `View Work` → root `TabView` selection callback → Work tab. The
fixture proves the control is present in a true empty API state; the source-bound
native contract proves the callback changes the same `tab` state owned by the
root shell. A direct simulator tap could not be recorded while the host UI was
locked, so this is not labeled physical-device or touch proof.

## Verification

- Generic iOS Simulator build — PASS.
- `python3 tools/verify_ios_proof.py` — 78 current captures PASS.
- `python3 -m unittest tests.test_ios_theme tests.test_ios_contract` — PASS.
