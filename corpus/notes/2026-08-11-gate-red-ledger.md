# Gate red ledger — 2026-08-11

Every deploy-gate red today, classified. Written mid-incident as the first
concrete instance of the red-classification practice proposed after the
owner's observation that the suite reds more than it helps; the queued
follow-up ideas are the durable half (event-driven liveness 01KZRZTVG7,
catch-corpus 01KZRWGXT5).

| # | Candidate | Failed | Class | Disposition |
|---|---|---|---|---|
| 1 | decd878 | test_auto_merge (owner-retry hint pins) | TRUE CATCH | Real soundness hole in the Builds-cache fix: a linked worktree's `.git` mtime never moves, so the memoized recovery verdict survived candidate mutation. Fixed 5b11341 (memoize only the receipt-validation half; re-observe cleanliness live). |
| 2 | a9d90bc | test_auto_merge (same) | TRUE CATCH (repeat) | Same defect; tip moved before the fix landed. |
| 3 | 5b11341 | test_verification_policy_bridge (mid-run tamper proofs) | LIVENESS FLAKE | Contained child needed >45s to start under a ten-shard gate plus concurrent lane runs; the child never started, no candidate code involved. Bound widened to load_scaled(180) in 142e1fc. |
| 4 | 6cf423f | test_brain_server BrainDriverTest | LIVENESS FLAKE | Fixed 2.0s deadlines racing a 0.02s-interval thread under load (brain.runs 2 != 3, same face as trackb1's candidate on 08-10). All eight bounds load-scaled in 3b2d507. |
| 5 | f4c4e9a | shard 6 wedged (exit -6) | INFRA WEDGE | test_self_healing hung inside a git subprocess in `_tracked_worktree_identity`, with two leaked notification-apns threads in the dump. Watchdog SIGABRT worked as designed; candidate content innocent (its lanes ran green twice in landclean gates). Evidence forwarded to the leak-hunt session. |
| 6 | 0b86c84 | shard 2 wedged (exit -6) | INFRA WEDGE (repeat) | Identical stack shape, different module (test_delivery_binding → same service verify path → same git subprocess hang). Two occurrences in consecutive cycles, both while mission verifications ran concurrently; onset does not correlate with tree content (these shards were green in earlier cycles containing the same runtime code). Operator response: pause dispatch, re-gate on a quiet box. |

Side discovery of the day, same theme: tests/test_brain's doctrine pins
were red on main since the 3c18d16 split (~06:53) and INVISIBLE — no cycle
completed shard 7 because an earlier red always stopped it first (the
wedged-gate-truncates-the-red-list class). Caught pre-push by the new
landclean impacted-lane gate on its own first landing; fixed 75db660. It
had wrongly killed one respin mission's verification (STALE PIN class).

Ledger so far: 2 true catches (one defect), 2 liveness flakes, 2 infra
wedges, 1 stale pin. One product defect stopped; five cycles lost to
non-defects while a product-down fix waited to deploy. That ratio is the
argument for the queued programs: event-driven liveness seams, structural
pins over literals, and recording this classification mechanically at
verdict time so the scoreboard carries it.
