---
title: Fix: Brain retry loop on `oracle.reply_schema_invalid` gets no diagnostic to self-correct
source: ~/.claude/plans/you-are-the-operator-delegated-diffie.md (Claude Code plan-mode file, imported 2026-09-11)
fetched: 2026-08-22
topics: session plan, claude code, agent os
kind: historical
corpus_status: historical
status: session plan record; outcome and current status live in the graph, not here
---

# Fix: Brain retry loop on `oracle.reply_schema_invalid` gets no diagnostic to self-correct

## Context

This session's assignment (standing intent `01M0AGYTBK68HTB9PSZTYT4Q81`, PR642
phase 3) shows the Brain stuck retrying `plan_queued` for WP 3.4
(`01M0AZ19KBRC4MGF47YRV3Z489`, engine `claude`): five consecutive attempts all
fail with `oracle.reply_schema_invalid`, and attempt 2 escalates to
`brain.turn_no_progress` ("Brain repeated the same rejected proposal and
error; ... owner direction is required").

The turn-feedback loop is *designed* to let the Brain read back its own
rejected JSON (`rejected_response_head`) and correct the one field that broke
schema validation. But in every observed `operator_brain.turn_feedback` event,
`response_head` is `""` and `response_digest` is the same constant
(`sha256:12ae32c...`) across attempts with different prompts — the Brain is
never shown what it actually wrote, so it cannot self-correct and instead
repeats the identical proposal, which trips the no-progress guard.

Root cause, confirmed by reading the code (not the schema mismatch itself —
that text is a red herring the diagnostics currently hide):

- `agentos/oracle/transport.py:667-682` (`_project_schema_checked_reply`)
  raises `OracleError("oracle.reply_schema_invalid")` with **no `detail`**,
  discarding the raw `message` text it has in scope, on both the
  non-JSON path (679) and the schema-mismatch path (681).
- `agentos/brain.py:4096-4105`, the `try/except Exception as exc` around
  `_run_model_turn(...)` in the operator-turn path, calls
  `self._record_turn_feedback(exc, None, ...)` — the `response` argument is a
  **hardcoded `None`**, not the failed reply.
- `_response_text(None)` (brain.py:417-422) → `""`; `_digest("")`
  (brain.py:413-414, which hashes `json.dumps("")` = `'""'`) → the constant
  digest observed. `response_head` (brain.py:2590) is likewise always `""`.
- That `response_head` is exactly the field threaded into the next prompt as
  `turn_feedback.rejected_response_head` (brain.py:539-551), so the Brain's
  instruction to "correct this exact error" arrives with nothing to correct
  from.

Note: this is a distinct code path from the existing
`BrainResponseRejectionTest` coverage in `tests/test_brain.py`, which uses a
`RawTransport` that returns an `OracleTurn` directly and exercises the
*in-process* parse/validate failure branch (`brain.py:4112-4120`, which
already correctly passes `turn` instead of `None`). The broken branch is only
reached when the *transport itself* raises (real Claude CLI transport
schema-checking its own reply before returning) — no existing test covers it.

## Fix

Two small, mechanically linked changes so the raw rejected reply text flows
end-to-end from the transport into the next prompt:

1. **`agentos/oracle/transport.py`**, `_project_schema_checked_reply`
   (lines 679 and 681): attach the raw `message` as `.detail` on the raised
   `OracleError`, matching the pattern already used by other `OracleError`s
   in this file (e.g. `oracle.request_schema_rejected`, ~line 396):
   ```python
   except OracleError:
       raise OracleError("oracle.reply_schema_invalid", message) from None
   if not _schema_valid(parsed, schema):
       raise OracleError("oracle.reply_schema_invalid", message)
   ```

2. **`agentos/brain.py:4101-4102`**: use the exception's detail instead of a
   hardcoded `None` as the `response` argument:
   ```python
   return self._record_turn_feedback(
       exc, getattr(exc, "detail", None), disposition="retryable",
       ...)
   ```

With both changes, `_response_text`/`_sanitized_response_head` (which already
handle a plain string correctly) will populate real `response_head` /
`response_digest` values, and the next turn's prompt will carry the Brain's
actual prior JSON in `rejected_response_head` — restoring the intended
self-correction loop. `error_detail` (brain.py:2587-2589) also stops being a
redundant copy of the error code and starts carrying the same raw text.

No other call sites need changing: `brain.py:4116` (the parse/validate
except-branch) already passes `turn`, and other `OracleError` raise sites
already attach useful detail.

## Tests to add

- `tests/test_oracle_transport_schema_conformance.py`: extend
  `test_non_json_reply_rejected_for_every_transport` and
  `test_claude_wrong_shape_reply_regression` (or add a sibling test) to
  assert `OracleError.detail == message` after the change, i.e. the raw
  rejected text survives on the exception for every transport in
  `TRANSPORTS`.
- `tests/test_brain.py`: add a test in (or alongside)
  `BrainResponseRejectionTest` that exercises the *transport-raises* path
  specifically — a fake transport whose `run_turn` raises
  `OracleError("oracle.reply_schema_invalid", "<bad-json-text>")` — and
  asserts the resulting `operator_brain.turn_feedback` event has
  `response_head == "<bad-json-text>"` (not `""`) and that the next prompt's
  `turn_feedback.rejected_response_head` carries it forward. This is the
  regression test for the exact bug found in this session.

## Out of scope

The `_PRODUCT_GATE_SCHEMA.frame.owner_authority_decision_id` field
(`agentos/brain.py:148`) is non-nullable while its sibling `frame` object is
nullable as a whole — a real strictness wrinkle worth a second look, but
without visibility into what the Brain actually sent, there's no evidence
this (rather than some other field) is what's failing WP 3.4's `plan_queued`
attempts. Once this diagnostics fix lands and the Brain retries, the real
rejected JSON will be visible in `turn_feedback` and can be root-caused
directly instead of guessed at. Do not change the product-gate schema in
this pass.

## Verification

- `python3 -m unittest tests.test_oracle_transport_schema_conformance` and
  `python3 -m unittest tests.test_brain` (hermetic, targeted lanes — these
  are the touched modules).
- Manually trace one existing failing scenario: with the fix applied, a
  transport that raises `OracleError("oracle.reply_schema_invalid", msg)`
  should produce a `turn_feedback` event with non-empty `response_head`
  equal to (a sanitized/truncated) `msg`, and a `response_digest` that varies
  per distinct `msg` instead of being the constant
  `sha256:12ae32cb1ec02d01eda3581b127c1fee3b0dc53572ed6baf239721a03d82e126`.
