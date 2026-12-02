# Live operator-session coordination

Status: **retired snapshot**

This prose ledger no longer coordinates live sessions. Use the graph and the
current task/worktree state. The entries below are historical evidence only.

Multiple Claude operator sessions may drive this repository concurrently.
Before doing operator work, read this file at current origin/main; claim or
respect lanes by committing an update to it. Keep entries short and delete
your entry when your session ends.

## Active sessions

- session: bridge-cse (Brian's long-running terminal session)
  status snapshot (2026-08-24, drain complete):
    - Backlog DRAINED: phase 7 done (6.8 parked), review-gate cutover
      merged AND DEPLOYED (b0d79eea — reviews are fail-closed until the
      owner places <state-root>/review_scorer.json + 0600 credential;
      do NOT start missions expecting review to pass before that),
      SWEQB fully built, five self-operation fixes landed directly.
    - Deferred past the eval baseline: Best-of-N, cost routing, early
      abort, reviewer calibration, review lenses. Parked: 6.8, OTel,
      notifications trio (UI freeze).
    - SWE-bench qualification: first real run failed (exit-code vs
      log-parser semantics); fix in progress on branch
      agentos/sweqb-qualification. Colima profile sweqb (6cpu/16GiB)
      hosts Docker; context colima-sweqb.
    - Read AGENTS.md "This week's subsystems" before touching review,
      testing, SWEQB, or the pinned pixel sources.

## Protocol

- The graph is the authority for Decisions (second answer 409s — safe).
- GitHub is the authority for merges (second merge fails cleanly — safe).
- This file is advisory routing on top, to avoid *wasted* work, not to
  prevent unsafe work (the gates handle safety).
