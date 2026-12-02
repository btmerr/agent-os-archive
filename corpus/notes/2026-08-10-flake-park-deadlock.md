# Flake-park deadlock (2026-08-10)

A live deadlock class worth a named remedy, observed during the two-session
recovery drain.

## What happened

1. A gate-red fix-forward (`56d90b0`) merged to main. Its full unsharded
   enumeration was **green** (REAL_EXIT=0) — but the continuous-deploy gate,
   running 10 shards under a concurrent 21-mission load, **flaked** and
   recorded `candidate_gate_failed` on `56d90b0`.
2. The deploy loop's `retry: new_commit` rule (correct by design: never
   re-gate the same red sha) means `56d90b0` stays parked until `origin/main`
   advances past it.
3. Simultaneously, the active mission convoy was failing every review for
   ~40 minutes (a separate common-cause issue), so **nothing merged** and
   main stayed frozen at `56d90b0`.

Result: a deadlock. The flake-park needs a *new commit* to clear; the convoy
producing new commits was stalled. The deploy cannot self-recover — it is
waiting for forward progress that the stalled convoy cannot provide.

## The manual break

Landing any green commit that advances main re-gates `56d90b0`'s content
(this note is that commit). Deploy duty coordinated across both sessions
before landing under the shared-deploy rule.

## The durable remedy (queued)

A flake-park is only a deadlock when no fresh commit is coming. The
continuous-deploy loop should distinguish "red because a real lane failed"
from "red under load with a clean sequential re-run," and for the latter
allow one bounded re-gate of the *same* sha (structural evidence only, never
a clock) rather than requiring main to move — the P1.D flake-rerun policy
generalized to the deploy gate, not just verification. Until that lands,
a stalled convoy plus a gate flake can freeze deploys indefinitely.
