---
title: Fix the Operator Brain silent stuck-loop (oracle.reply_schema_invalid)
source: ~/.claude/plans/you-are-the-operator-binary-tower.md (Claude Code plan-mode file, imported 2026-09-11)
fetched: 2026-08-22
topics: session plan, claude code, agent os
kind: historical
corpus_status: historical
status: session plan record; outcome and current status live in the graph, not here
---

# Fix the Operator Brain silent stuck-loop (oracle.reply_schema_invalid)

## Context

This session opened with a raw dump of an "Operator Brain" turn — the prompt
and state normally sent to the LLM that proposes mission actions for Agent
OS's autonomous pipeline — showing five consecutive `oracle.reply_schema_invalid`
failures for `standing_intent_id 01M0AGYTBK68HTB9PSZTYT4Q81` (the WP 3.1/3.3/3.4/3.6
work), with no owner text explaining what was wanted. I did not act as
Operator Brain and emit mission actions (approve/land/cancel/etc.) from a
planning session — that would mean autonomously issuing real pipeline actions
without you asking for that. Instead I investigated why the loop was stuck.

Two Explore agents read the live code and the live `graph.sqlite3` DB and
confirmed this is a **real, ongoing production bug**, not a one-off blip:

- The loop has been recurring intermittently since **2026-08-18**, still
  happening now (2026-08-22) — 5+ days.
- 189 `operator_brain.turn_feedback` events and 49 separate
  `brain.turn_no_progress` ("repeated the same rejected proposal") events
  recorded for this one standing intent.
- It has **never once escalated to you**. The "owner direction is required"
  report text is just Event payload nobody surfaces as a Decision.

Root cause is four compounding bugs in `agentos/brain.py` /
`agentos/oracle/transport.py`. Fixing all four is what actually stops the
silent loop; fixing only one leaves the others starving the fix (see
dependency note below).

## The four bugs

1. **Raw failing model output is never captured.** `_project_schema_checked_reply`
   (`agentos/oracle/transport.py:667-682`) raises a bare
   `OracleError("oracle.reply_schema_invalid")` with no payload. Brain's
   `step()` except block (`agentos/brain.py:4096-4105`) hardcodes
   `response=None` into `_record_turn_feedback`, so the persisted
   `response_head` is `""` and `response_digest` is `sha256("")` — verified
   live against event `01M0PHAQBGV3K1BE309B6MX2GY`. There is nothing to
   root-cause from; a re-run is the only way to see the bad output, and even
   that isn't guaranteed byte-identical.

2. **Episode identity uses a volatile digest, so unrelated board churn resets
   the retry counter.** `_turn_episode_id` (`agentos/brain.py:2534-2546`,
   called from `step()` at `4085-4087`) hashes the raw `state_digest`
   (`sense()`'s full projection, including `heartbeat_at`/`age_seconds`/
   engine-health timestamps). A separate, deliberately-stripped
   `progress_digest()` (`brain.py:1683-1707`) already exists and is what
   `brain_driver.py` uses to decide whether to even wake up — but
   `_turn_episode_id` doesn't use it. Any unrelated tick mints a new episode
   id mid-loop, so the 2-strike-then-stop detector keeps restarting from
   attempt 1 instead of accumulating.

3. **The dedup fingerprint churns on nondeterministic subprocess noise.**
   `_record_turn_feedback`'s fingerprint (`agentos/brain.py:2585-2599`) hashes
   `{error_code, error_detail, response_digest}`. For `oracle.turn_failed`,
   `error_detail` embeds raw stderr/stream tails. Verified live: one episode
   had an **identical `response_digest` across 13 consecutive attempts**
   (the model was genuinely repeating itself) yet the fingerprint differed
   almost every time because of stderr noise — so `status` stayed
   `"retryable"` for all 13 attempts and the breaker never fired.

4. **The real escalation path is dead code.** `_project_turn_feedback`
   (`brain.py:491-502`) has a special case for an
   `operator_brain.turn_feedback_exhausted` event kind that would produce a
   hard-terminal result — but nothing anywhere in the codebase ever writes
   that event kind. Compare to `brain_transport_health.py`'s
   `_raise_transport_attention_decision`, which *does* raise a real Decision
   and notify after 3 consecutive non-reasoning failures. No equivalent
   exists for repeated reasoning failures.

**Dependency order: Bug 1 → Bug 3 → Bug 2 (independent, order-flexible) → Bug 4.**
Bug 3's fix (prefer `response_digest` in the fingerprint) only becomes
trustworthy once Bug 1 makes that digest real. Bug 4's cross-episode counter
only accumulates meaningfully once Bug 2 stops episode churn and Bug 3 stops
fingerprint churn from preventing individual episodes from ever reaching
`status == "failure"`.

## The fix

### Bug 1 — capture the raw response on transport-level schema failure
- `agentos/oracle/transport.py:667-682` (`_project_schema_checked_reply`):
  attach the raw `message` text to the raised `OracleError` as a new
  `.raw_response` attribute (both raise sites — the `except OracleError`
  re-raise and the `_schema_valid` failure). Leave `.detail` untouched (it's
  a separate, structured field used elsewhere for provider debug context —
  confirmed via grep no other consumer reads `.detail` for this code path).
  All 6 transports funnel through this one function, so this fixes every
  provider at once.
- `agentos/brain.py:4096-4105`: change the hardcoded `None` to
  `getattr(exc, "raw_response", None)`. Every other exception type this
  block handles still gets `None` (unchanged behavior); only
  `oracle.reply_schema_invalid` changes.
- No changes needed inside `_record_turn_feedback` — `_sanitized_response_head`
  and the digest computation already do the right thing for a real string,
  including the existing secret-redaction pipeline.

### Bug 3 — stop the fingerprint from churning on subprocess noise
- `agentos/brain.py`, near `_sanitized_response_head`: add a
  `_normalized_detail_for_fingerprint()` helper that strips timestamps, hex
  ids, pids, durations, and bare numbers from `error_detail` (regex-based;
  used only for fingerprinting, never for the persisted/displayed
  `error_detail`).
- `_record_turn_feedback` (`brain.py:2585-2599`): prefer
  `{"error_code": error_code, "response_digest": response_digest}` for the
  fingerprint whenever `response_digest` is real (i.e. not
  `sha256("")` — reliable now that Bug 1 is fixed); fall back to
  `{"error_code": error_code, "error_detail": normalized_detail}` only for
  genuinely response-less failures (no reply ever produced, e.g.
  `oracle.turn_failed`/network errors).

### Bug 2 — use the stable digest for episode identity
- No change to `_turn_episode_id`'s signature/body — grep confirmed nothing
  depends on it encoding volatile fields; it's treated as an opaque stable
  key everywhere it's read.
- Change what's passed in at the two call sites:
  - `step()` (`brain.py:4085-4087`): pass `self.progress_digest(state)`
    instead of the raw `state_digest`, for the episode-id computation only.
    The raw `state_digest` keeps flowing everywhere else (prompt,
    `world_digest`, the persisted `state_digest` field, the
    `_validate_batch` freshness check) — only episode *identity* changes.
  - `_record_action_feedback` (`brain.py:2794-2797`): same substitution,
    keep `state` from `self.sense()` instead of discarding it.

### Bug 4 — make the exhaustion path real and owner-visible
- New file `agentos/brain_reasoning_health.py`, mirroring the existing
  `brain_transport_health.py` pattern exactly (durable Event kind +
  computed streak, read back never replayed): `record_reasoning_turn_outcome`,
  `reasoning_exhaustion_streak`, threshold `3` within a 24h window (tune if
  needed — 3 stuck episodes in 24h would have caught this on day one instead
  of running silently for 5 days).
- `agentos/brain.py`: in `_record_turn_feedback`, when `status == "failure"`
  for the operator role, call a new `_handle_reasoning_exhaustion(...)`
  method (mirrors `_raise_transport_attention_decision` at `brain.py:2686-2711`
  exactly): records the outcome, and on the threshold crossing (`==`, not
  `>=`, so it fires once per crossing) writes the
  `operator_brain.turn_feedback_exhausted` event (finally exercising the
  dead-code path at `brain.py:491-502`) **and** raises a real `Decision` node
  via `self.service.notifier.notify(decision)` — the part that's been
  missing entirely. Optionally wire the same call into
  `_record_action_feedback` for the analogous action-phase loop class.

## Tests

- `tests/test_oracle_transport_schema_conformance.py`: new test asserting
  `exc.raw_response == message` across all transports for both non-JSON and
  wrong-shape replies.
- `tests/test_brain.py`: new test double (mirrors `SequencedFailureTransport`)
  that raises `oracle.reply_schema_invalid` with `.raw_response` set, via an
  operator-role `step()` call; assert the persisted event's `response_head`/
  `response_digest` reflect the real text, not `""`/`sha256("")`.
- `tests/test_brain.py`: fingerprint-noise test — two failures with identical
  `raw_response` but differing timestamp/pid-shaped `error_detail`; assert
  the 2nd attempt reaches `status == "failure"`. Plus a focused unit test for
  `_normalized_detail_for_fingerprint`.
- `tests/test_brain.py`: episode-stability test — identical rejected
  proposal across two `step()` calls with an unrelated volatile-field-only
  board mutation between them; assert `turn_episode_id` unchanged and the
  2nd attempt reaches `status == "failure"`. Plus a negative test proving a
  genuinely progress-relevant change still mints a new episode id. Run the
  full `test_brain.py` suite after this change — existing exact-episode-id
  assertions use static test-double worlds so should be unaffected.
- New `tests/test_brain_reasoning_health.py`, mirroring
  `tests/test_brain_transport_health.py`'s structure.
- `tests/test_brain.py`: new `BrainReasoningExhaustionTest` mirroring
  `BrainTransportHealthTest` — 3 separate stuck episodes in a row raise
  exactly one `Decision` with `kind == "operator_brain.reasoning_exhausted"`
  and `consecutive_episode_failures == 3`; a 4th/5th repeat does not raise a
  second Decision; a real progress event or a window-expired gap resets the
  streak.

## Verification

- `python3 -m unittest tests.test_oracle_transport_schema_conformance
  tests.test_brain tests.test_brain_reasoning_health` (hermetic, targeted —
  matches this repo's mission-verification convention: touched modules only,
  never bare `make test`).
- After landing, check whether `standing_intent_id 01M0AGYTBK68HTB9PSZTYT4Q81`
  is still cycling in the live `graph.sqlite3`; if so, it should now surface
  as a `Decision` (`operator_brain.reasoning_exhausted`) within 3 stuck
  episodes instead of continuing to retry silently.

## Explicitly out of scope for this plan

I am not going to respond to the original dump by emitting Operator Brain's
JSON action schema (approve/land/cancel/retry/etc.) — that's a live
production action surface, not something to drive from a planning session on
your behalf. If you want the actual stuck mission(s) (WP 3.1/3.3/3.4/3.6)
moved forward in the meantime — e.g. manually retrying or replanning outside
the broken loop — say so explicitly and I'll treat that as its own request.
