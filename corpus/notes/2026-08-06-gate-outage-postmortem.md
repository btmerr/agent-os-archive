# 2026-08-06 Deploy Gate Outage Postmortem

## Summary

On the evening of 2026-08-06 the deploy gate wedged at `alive=1/10` for
roughly five hours, parking every deploy behind it. The wedge was caused by
a shutdown hang introduced by the #471 relatedness redesign. Because the
gate hung instead of failing, it silently **censored** its own failure
list: the handoff that finally diagnosed the outage found three
`test_server`-lane regressions, but reality was five. Recovery went
direct-to-gate (fixes as `5d4ed73` and `4bbc960`, landed via fastlane
landclean) after the wedged shard was killed by hand. A second,
unrelated unrecorded-improvement ratchet red followed a few hours later
(`389c196`) and produced a new spec-authoring rule. Two systemic fixes
came out of the incident: gate wedged-shard detection (`#484`) and a
queued hermetic characterization lane idea
(`01KZD14V743YH5XFHV2G0GRW9M`).

## Timeline

1. **The wedge.** The #471 relatedness redesign changed the cooccurrence
   rebuild entry from async (debounced worker with a join/stop-relaunch
   shutdown contract) to synchronous. The gate lane's shutdown test then
   blocked forever on the mocked rebuild — there was no async worker left
   to join — and every gate run stalled at `alive=1/10`. Deploys queued
   behind the gate for about five hours with no red, no green, just a
   hung shard.
2. **Diagnosis censored by the wedge.** Because the gate never finished a
   run, the failure surface visible to the handoff was whatever had been
   captured before the wedge plus manual investigation — three
   `test_server`-lane regressions. The wedge itself hid two more failures
   that could only be seen once the gate could actually complete a run.
3. **Recovery, direct-to-gate.** The wedged shard (0% CPU, running for 35
   minutes, and — once inspected — a superseded candidate whose fix had
   already been picked up elsewhere) was killed by hand to unblock the
   gate. Fixes landed as two commits via fastlane landclean, bypassing
   the normal mission-verification path because these are gate-only,
   supervisor-spawning lanes mission verification cannot see (precedent:
   `6cae023`):
   - `5d4ed73` — "unwedge the deploy gate — four test_server-lane
     regressions fixed direct-to-gate" (regressions 1–4 below).
   - `4bbc960` — "re-record near_clone_lines 4256 -> 4250 — the fifth red
     hiding behind the wedged gate" (regression 5 below), landing once
     shard 6 could run again after `5d4ed73` cleared the hang.
4. **A second unrecorded-improvement ratchet red.** Hours later, `#483`'s
   shared-client-module migration shrank `agentos/web/app.js` by 7 lines
   without re-recording the hotspot baseline in the same change — the
   exact same *legal-move-turns-gate-red* shape as the `near_clone_lines`
   case, just on a different ratcheted measure. It was fixed and landed
   as `389c196` ("re-record app.js loc 3061 -> 3054 (+ the paid-for skill
   rule)"), which also added the corresponding rule to the
   `agentos-spec-authoring` skill: structure-ratchet baselines are
   drift-gate pins, and a mission that moves a ratcheted measure in
   either direction must carry `tools/slopcheck_baselines.json` with it.
5. **Systemic fixes.** `#484` gave `tools/test_gate.py`'s shard watchdog
   true wedged-shard detection, and a hermetic characterization lane idea
   was queued for later work.

## The five regressions (not three)

The handoff diagnosed three `test_server` regressions. The wedge hid two
more. All five, with root cause:

1. **Cooccurrence shutdown hang (the wedge itself).** #471's relatedness
   redesign replaced the async debounced rebuild worker with a
   synchronous entry, breaking the shutdown join/stop-relaunch contract
   the gate lane's shutdown test depended on. The mocked rebuild never
   returned, so the test — and every gate shard behind it — blocked
   forever. Fixed by restoring the async worker and repinning #471's
   `SyncRebuildEntryTest` as `AsyncRebuildEntryTest`; the sync entry
   itself was the regression, not the bounded rebuild logic underneath
   it.
2. **Mission-page coalescing patch-site break.** The mission-pages
   decomposition (`01KZ50FG9Y` seam 3) moved the `MissionSummaryPages`
   seam builder off the service delegate's route path. The gate test was
   still patching the old location, so it observed 0 calls instead of 2
   and failed — the mutation-token cache itself was intact. Fixed by
   updating the gate test to patch the new seam builder location.
3. **`#473` `stream_path` vault-path leak.** `#473` exposed per-attempt
   `stream_path` for every attempt instead of only attempts that ended in
   error, leaking the oracle-stream-vault absolute path into
   running/done projections. Fixed by restricting exposure back to
   failed attempts only, with `docs/AGENT_API.md` updated in the same
   change and `#473`'s lane test repinned.
4. **Environment-coupled `ServeCompositionTest` reading the live
   `brain.enabled` override.** `ServeCompositionTest._unsplit_policy` had
   no pin for `brain.enabled` and fell through to the owner's LIVE
   policy override in `/settings`. Toggling the Brain off in production
   settings turned this gate lane red with no code change at all — a
   test coupled to live environment state rather than a fixture. Fixed
   by pinning `brain.enabled` explicitly in the test.
5. **Stale `near_clone_lines` structure-ratchet baseline.** An
   unrecorded improvement — the evening's `product_core` dedupe wave —
   shrank near-clone shapes by 6 lines without re-recording the ratchet
   baseline in the same change (a legal move the test's own rules
   permit, but only if the baseline is carried along). This was invisible
   until `5d4ed73` cleared the cooccurrence hang and shard 6 could
   complete again, at which point the gate failed red on exactly this.
   Fixed by re-recording `near_clone_lines` 4256 -> 4250 in `4bbc960`.

## Why the wedge censored the failure list

A gate that hangs instead of failing doesn't just delay a red — it
**truncates** the known-red list. Every regression downstream of the
first shard that never finishes is invisible until something forces the
gate to complete a run. Here, the handoff's diagnosis of three
`test_server` regressions was accurate for what it could see, but the
wedge meant the `near_clone_lines` ratchet failure (regression 5) simply
never had a chance to surface — shard 6 couldn't run to completion behind
the hung shard. The operational lesson: **a wedged gate truncates the
known-red list, so always re-enumerate the full failure set after
unwedging** rather than trusting the pre-wedge diagnosis as complete.

## The both-directions ratchet rule

Two unrecorded-improvement reds happened in the same night
(`near_clone_lines` in regression 5, and `app.js` loc in the `#483`
follow-up that landed as `389c196`), on two different ratcheted measures,
via the identical mechanism: code shrank in a good way, but the
structure-ratchet baseline in `tools/slopcheck_baselines.json` wasn't
re-recorded in the same change, so the gate went red on an improvement.
Structure-ratchet baselines are drift-gate pins in **both directions** —
they exist to catch regressions (measure grows) but they equally demand
an update when a mission legitimately shrinks a ratcheted measure. A
mission that moves a ratcheted measure in either direction must carry
`tools/slopcheck_baselines.json` with it in the same change. This rule
was codified into the `agentos-spec-authoring` skill alongside `389c196`.

## Systemic fixes

- **`#484` — gate wedged-shard detection.** `tools/test_gate.py`'s shard
  watchdog now detects a truly wedged shard by requiring flat CPU time
  *and* flat output growth across `WATCHDOG_WEDGE_WINDOWS` (3) consecutive
  `WATCHDOG_REPORT_SECONDS`-long windows before killing it. A shard that
  is merely slow between subtests or blocked on one slow I/O call still
  burns CPU or writes output in at least one window; only a genuinely
  hung process (deadlocked thread, blocked forever on a lock or socket)
  stays flat across several windows in a row. This turns a future
  cooccurrence-shutdown-style hang into an honest, timely red instead of
  a multi-hour silent wedge.
- **Hermetic characterization lane (queued, `01KZD14V743YH5XFHV2G0GRW9M`).**
  An idea to give gate-only, supervisor-spawning lanes (like the
  cooccurrence shutdown test) a hermetic characterization path that
  mission verification can actually see, so regressions of this shape
  don't require a direct-to-gate fastlane landclean to fix. Not yet
  implemented.

## Lessons

- **A wedged gate truncates the known-red list.** Always re-enumerate
  the full failure set after unwedging a hung gate rather than trusting
  a pre-wedge diagnosis; a hang hides everything downstream of the first
  stuck shard, not just the shard that's visibly stuck.
- **Structure-ratchet baselines are drift-gate pins in both directions.**
  They must move with a mission whether the tracked measure grows
  (regression) or shrinks (improvement); a shrink without a baseline
  update is a legal-move-turns-gate-red trap, and it happened twice in
  one night on two different measures.
- **Gate-only lanes hide merged regressions from mission verification.**
  Supervisor-spawning lanes like the cooccurrence shutdown test and the
  `ServeCompositionTest` live-override coupling aren't visible to normal
  mission verification, so regressions in them can land and sit
  undetected until the gate itself runs — by which point recovery has to
  go direct-to-gate rather than through the standard mission path.

## References

- Commits: `5d4ed73` (unwedge, regressions 1–4), `4bbc960` (regression 5,
  `near_clone_lines` re-record), `389c196` (second unrecorded improvement,
  `app.js` loc re-record + spec-authoring rule).
- PRs: `#483` (shared-client-module migration that triggered the second
  ratchet red), `#484` (gate wedged-shard detection), `#485`
  (containment-hazard preflight extension), `#486` (work.js migration
  onto shared csrf/escape helpers).
- Idea: `01KZD14V743YH5XFHV2G0GRW9M` (hermetic characterization lane,
  queued).
