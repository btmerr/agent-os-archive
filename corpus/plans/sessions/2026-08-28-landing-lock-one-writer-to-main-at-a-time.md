---
title: Landing lock: one writer to main at a time
source: ~/.claude/plans/can-we-use-some-merry-cat.md (Claude Code plan-mode file, imported 2026-09-11)
fetched: 2026-08-28
topics: session plan, claude code, agent os
kind: historical
corpus_status: historical
status: session plan record; outcome and current status live in the graph, not here
---

# Landing lock: one writer to main at a time

## Context

Brian: "can we use some sort of queue system... agent os keeps running into
itself." Scope he chose: **merges to main**. Mechanism he preferred: GitHub's
native merge queue — but that is **unavailable**: merge queues require an
organization-owned repo (Team/Enterprise for private), and btmerr/agent-os-v1
is a personal-account private repo (verified via `gh api`: owner_type=User,
private=true). The alternative would be migrating the repo to an org on a
paid Team plan; absent that, we build the serialization inside Agent OS.

Why it keeps colliding — exploration found **five independent writers to
main with no shared lock**:

1. The factory merge (`MissionService.merge_delivered`) — serialized only by
   `_repo_merge_lock` ([service.py:3605](../../../agentos/service.py)), a
   **process-local** `threading.RLock`; its own docstring admits the CLI
   poll/run verbs build a second service outside it.
2. The deployer's drift re-record (`Deployer._drift_rerecord`,
   [deploy.py:1441](../../../agentos/deploy.py)) — pushes **directly to main**,
   invisible to the merge lock.
3. `tools/fastlane.py landclean/landpr/landmain` — operator pushes to main,
   no lock; losers get "PUSH-RACE" and a manual re-drive.
4. `tools/operator.py land` (the toll commit) — delegates to landclean.
5. Humans / interactive sessions running `gh pr merge` — nothing governs it;
   the "One merger" rule in OPERATING_CONTEXT.md is prose, not mechanism.

The cost is real: late `stale_inputs`/`merge.base_changed` failures burn the
bounded recompose (1) / mechanical-redelivery (2) retry budgets on
self-inflicted base movement, and this session personally hit the race twice
merging PR #830.

## Design

**A cross-process, per-repo landing mutex** (flock), not a FIFO queue:
contention is a few landings/hour, the driver already retries `merge_busy`
harmlessly, and flock auto-releases on process death (every main mutation is
one atomic ref update, so a dead holder never leaves a torn state). FIFO
tickets can layer on later if starvation is ever observed. All main-writers
run on this Mac (remote hosts push mission branches only — verified), so a
local flock on the shared state root is sound.

## Implementation steps (each independently green)

### 1. New module `agentos/landing.py` (+ `tests/test_landing_lock.py`)
- Lock file: `<state_root>/landing/<sha256(identity)[:16]>.lock`.
  **flock is the only truth; the JSON record inside the lock file is
  narrative** (kind: mission|deploy_drift|operator|interactive, pid,
  acquired_at). **Never unlink lock files** (the two-inodes flock bug).
- API: `acquire(identity, *, state_root, owner, blocking, timeout) ->
  LandingHandle|None`; `held(...)` context manager raising `LandingBusy`
  (carries the probed holder); `probe()`/`status()` — a fresh-fd
  `LOCK_NB` attempt is how held-ness is decided, so status stays truthful
  after crashes (`record_stale: true`).
- `LandingMutex`: drop-in for `threading.RLock` (acquire(blocking)/release,
  reentrant; flock taken on 0→1 depth) — this is what service.py gets.
- Identity via the existing `resolve_repository_identity` (alias map under
  the state root), with a `!unresolved:<path>` fallback mirroring service's
  `!refused:` keys.
- Lock-ordering invariant in the docstring: deploy-tx flock → landing flock
  only; RLock → flock only; never reversed.
- Tests are subprocess-based (flock is per-process): contention, blocking
  timeout, SIGKILL-crash truthfulness, same-inode invariant, reentrancy.
  Do NOT register in gate_manifest hermetic_modules (spawns children).

### 2. Deployer wiring — [deploy.py](../../../agentos/deploy.py) `_drift_rerecord`
Wrap recompute→commit→push in `landing.held(..., owner={"kind":
"deploy_drift"}, blocking=True, timeout=120)`; on `LandingBusy` return None
(parks; next cycle retries). Runs inside the deploy-tx flock — ordering per
invariant. Extend `tests/test_continuous_deploy.py`.

### 3. Operator verbs — [fastlane.py](../../../tools/fastlane.py)
- `landclean`: hold from the clone's `git fetch` through the push (the
  critical section spans compose→gate→push). On busy: `LANDING-LOCK BUSY
  (held by <kind> pid <p> since <t>)`, exit 2 — refused *before* wasting a
  gate run.
- `landpr`, `landmain`: same wrap.
- New verb `mergepr <number>`: landing lock + `gh pr merge <n> --squash
  --delete-branch` — byte-identical GitHub semantics to today's habit, just
  serialized. (`operator.py land` needs nothing; it delegates to landclean.)
- Extend `tests/test_fastlane_tool.py`.

### 4. Service wiring — [service.py](../../../agentos/service.py) (ratchet hotspot: keep thin, land via `operator.py land` so the toll re-records)
- `_repo_merge_lock` (:3605): body swap to construct/cache
  `landing.LandingMutex(key, self.state_root, owner={"kind": "mission"})` —
  covers all three call sites (merge_delivered :3646, settlement :1968,
  redelivery :6340) with zero call-site edits. Cross-process contention
  surfaces through the existing `merge_busy` return. Also mechanically
  narrows the documented CLI split-brain for merges.
- `_attempt_baselines_conflict_resolution` (:1694): take the same mutex
  non-blocking; on busy record `reason="landing_busy"` WITHOUT stamping
  `attempted_head` (a busy decline must not consume the one-shot doctrine);
  gate+push under the lock.
- Extend `tests/test_auto_merge.py` (held lock → `merge_busy`; busy decline
  doesn't burn the one-shot attempt).

### 5. Hook — [session_guard.py](../../../tools/hooks/session_guard.py) Rule 4
Block bare `gh pr merge` (after Rule 2), steering to
`python3 tools/fastlane.py mergepr <num>`. This turns the "One merger" doc
rule into a mechanism for every hooked session. Extend
`tests/test_session_guard.py`. (Ships after step 3 so the target exists.)

### 6. Visibility — [doctor.py](../../../agentos/doctor.py)
`report["landing"] = {"locks": landing.status(root)}` in both deep and
shallow diagnose, try/except-degraded. Extend `tests/test_doctor.py`.

## Verification (end to end)
- Unit: the subprocess contention/crash tests in `tests/test_landing_lock.py`.
- Cross-writer: with a held handle, `merge_delivered(wait=False)` returns
  `merge_busy`; `landclean` refuses with LANDING-LOCK BUSY; `_drift_rerecord`
  parks — each proven in its extended suite.
- Live: acquire the lock manually (`python3 -c` holding it), run
  `agentos doctor` → landing section names the holder; release; run
  `tools/fastlane.py mergepr` on a real draft PR once one exists.
- `tests.test_structure_ratchet` green after the service.py step (toll paid
  in-landing per rollout note).

## Deliberately out of scope (stated so it isn't silent)
- Deploy-gate stale-tip proving (Brian excluded it).
- Planning-level idea double-claims; admission changes.
- Reducing slopcheck_baselines.json contention itself — conflicts still
  happen, but now against a main that holds still during each landing.
- Humans in unhooked raw terminals.
