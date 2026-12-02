---
title: Land a direct fix on main
when: the operator repairs Agent OS by hand because the drain is blocked by a harness defect
last_proven: 2026-11-08
---

# Land a direct fix on main

The landing worker composes the fix onto current main, runs the impacted lanes,
and pushes. Never push by hand and never bypass a red gate.

## Steps

1. Make a worktree from current main, never from the shared checkout:
   `git worktree add --detach <dir> origin/main`.
2. Make the change and its test. Add the test module to an existing lane in
   `tests/gate_manifest.json` when it is new.
3. Commit the candidate with a message that says what changed and why. From
   that candidate worktree (`<dir>`), list its selected checks with
   `python3 -B -m tools.release_gate --plan --base origin/main`.
   The plan compares committed objects. Uncommitted edits are not included.
4. Prove them in a disposable environment:
   `python3 tools/operator.py prove <dir> <module> <module> ...`.
   In zsh, a module list held in one variable must be split with `${=MODULES}`.
   Read `REAL_EXIT=0`; never trust a piped tail.
5. If proof required another edit, commit it and repeat the affected plan and
   proof. Then queue the complete tested commit set:
   `python3 tools/operator.py land <dir> --expect <number of commits>`.
6. Run the worker once: `python3 tools/operator.py drain --once`.
7. Landing moves main, which makes in-flight merge gates stale; prefer a moment
   with no gate running (see `release-hold.md` for how to see one).
8. If the fix grows a structure-ratchet hotspot, keep its complexity flat: move
   new branches into a helper, because the 50-line allowance holds only while
   `high_cc_functions` and `high_cc_mass` stay within their ceilings. Re-record
   with `python3 tools/slopcheck.py ratchet-baselines --write`. A hand re-record
   of `tools/slopcheck_baselines.json` conflicts with every running Build that
   re-records the same file: the merge reconciler in `agentos/runner/deliver.py`
   only explains another Build's change, so each such Build fails with
   `textual_conflicts` and needs a revision (2026-11-08: #1633, #1634, #1637).
   Avoid it while those Builds run.

## Verify

- The drain output prints `PUSHED <sha>` and `git log origin/main` shows it.
- If the fix has runtime effect, wait for the core release and confirm the
  deployed commit contains it (`release-hold.md`).
