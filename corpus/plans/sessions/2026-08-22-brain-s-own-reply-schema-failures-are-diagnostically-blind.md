---
title: Fix: Brain's own reply-schema failures are diagnostically blind
source: ~/.claude/plans/you-are-the-operator-woolly-willow.md (Claude Code plan-mode file, imported 2026-09-11)
fetched: 2026-08-22
topics: session plan, claude code, agent os
kind: historical
corpus_status: historical
status: session plan record; outcome and current status live in the graph, not here
---

# Fix: Brain's own reply-schema failures are diagnostically blind

## Context

This session opened mid-turn as the OperatorBrain, asked to emit a raw JSON
action for the current world state. But the session is running in Plan
Mode, which overrides that contract — no action can be taken directly.
Looking at the supplied `recent_brain_provenance`, the standing intent
(WP 3.1/3.3/3.4/3.6 drain) has now failed **three times in a row**, each
time with the identical pattern: attempt 1 → `oracle.reply_schema_invalid`
(status `retryable`), attempt 2 → the same error again, now classified
`brain.turn_no_progress` (status `failure`, "owner direction is
required"). Every one of these five failure events carries
`"response_head": ""` and the *exact same* `response_digest`
(`sha256:12ae32cb1ec...`) — regardless of differing state digests, prompt
digests, and prompt sizes (47505–52984 chars).

`corpus/notes/2026-08-19-operator-handoff.md` records the institutional
belief that `oracle.reply_schema_invalid` is "a transient claude flake;
plain retry works." That is no longer true here: it has now failed
identically three separate times without resolving. The reason plain
retry can't work is structural, not chance — the Brain is never told
*what* was wrong with its own prior reply, so its self-correction attempt
on retry is a blind guess.

## Root cause (verified by reading the code)

Two call sites throw away the raw model text the instant a transport-level
`oracle.reply_schema_invalid` fires, before it ever reaches the
diagnostic/telemetry layer that's designed to carry it.

1. **`agentos/oracle/transport.py:667-682`**, `_project_schema_checked_reply`
   — the function every transport (including Claude) funnels its final
   message through (unified in commit `e7b30056`, 2026-08-17, which also
   *tightened* Claude's own validation to actually enforce shape instead of
   silently accepting drift). Both raise sites drop the raw text:
   ```python
   except OracleError:
       raise OracleError("oracle.reply_schema_invalid") from None   # line 679
   ...
   if not _schema_valid(parsed, schema):
       raise OracleError("oracle.reply_schema_invalid")             # line 681
   ```
   `OracleError.__init__(self, code, detail=None)` — no `detail` is passed,
   so `exc.detail` is always `None`.

2. **`agentos/brain.py:4096-4105`**, the operator monitor's batch-turn call
   (`schema=BATCH_SCHEMA`, the path used by role="operator" board turns —
   exactly the path in the failing transcript):
   ```python
   try:
       turn, refusal = self._run_model_turn(
           prompt=prompt, model=turn_model,
           goal_id=intent.id if intent else None, schema=BATCH_SCHEMA)
   except Exception as exc:
       return self._record_turn_feedback(
           exc, None, disposition="retryable",          # <-- hardcoded None
           state_digest=state_digest, intent=intent,
           prompt_ref=prompt_ref, model=turn_model,
           episode_id=episode_id)
   ```
   `_record_turn_feedback` (`agentos/brain.py:2573`) computes
   `response_head = _sanitized_response_head(response)` and
   `response_digest = "sha256:" + _digest(_response_text(response))`. With
   `response` hardcoded to `None`, `_response_text(None)` → `""` always —
   which is exactly the empty `response_head` and constant `response_digest`
   seen in every failure event above.

This is a real, unguarded gap, not a documented design choice: the sibling
path for *semantic* rejections (`BrainError` from `_validate_batch`, e.g.
`test_schema_rejection_precedes_mutation` in `tests/test_brain.py:923`)
correctly passes the actual `turn` object through and its `response_head`
is populated. The chat/conversation path (`_reject_response`, tests at
`tests/test_brain.py:3331-3400`) also correctly captures and even
redacts/truncates real response text. Only this one *transport-level
exception* path in the monitor loop is blind. `_sanitized_response_head`
already exists specifically to safely surface "a rejected raw model
response" (its own docstring) — it's just never given anything to work
with here.

Net effect: every time the Brain's operator monitor turn fails schema
validation, the corrective `turn_feedback` re-injected into the next
prompt (`agentos/brain.py:4088-4094`) carries no information about what
was wrong. The Brain can't self-correct, so it repeats the same shape
mistake, gets classified `brain.turn_no_progress`, and stops — even though
a human (or the model, if shown its own bad output) could likely fix it in
one pass per lesson 5 of the shepherd doctrine ("precise corrective
replies... name the exact fix").

## Fix

Two small, symmetric changes, both restoring the raw text through the
existing `detail`/`response` plumbing rather than adding anything new:

1. `agentos/oracle/transport.py` — pass the raw `message` as `detail` at
   both raise sites in `_project_schema_checked_reply`:
   ```python
   except OracleError:
       raise OracleError("oracle.reply_schema_invalid", message) from None
   ...
   if not _schema_valid(parsed, schema):
       raise OracleError("oracle.reply_schema_invalid", message)
   ```

2. `agentos/brain.py:4101` — thread the exception's detail through instead
   of hardcoding `None`:
   ```python
   except Exception as exc:
       return self._record_turn_feedback(
           exc, getattr(exc, "detail", None), disposition="retryable",
           ...)
   ```

Both are additive to existing types/paths (`OracleError.detail` already
exists and is used this way elsewhere, e.g. `oracle.spec_readiness_blocked`
in `tests/test_brain.py:2076`; `_response_text`/`_sanitized_response_head`
already handle a plain string `response` correctly). No schema, API, or
telemetry-shape changes.

## Verification

- Add a test in `tests/test_brain.py` alongside
  `test_repeated_identical_gate_error_stops_as_no_progress` (~line 2021)
  that drives the operator monitor path (role="operator", `schema=
  BATCH_SCHEMA`) with a fake transport raising
  `OracleError("oracle.reply_schema_invalid", "<garbage-not-json>")`
  (the existing fake-transport helper at `tests/test_brain.py:111` already
  takes `(code, detail)` pairs), and assert the resulting
  `operator_brain.turn_feedback` event's `response_head` equals the raw
  text (not `""`) and `response_digest` varies between two different
  invalid replies.
- Run the targeted hermetic lane per this repo's own doctrine (lesson 2):
  `python3 -m unittest tests.test_brain` — never the full discovery suite
  for a contained check.
- Re-read `tests/test_oracle_transport_schema_conformance.py` after the
  `transport.py` change to confirm no existing test asserts `detail is
  None` for `reply_schema_invalid` (would need updating if so).

This is a direct code fix, not a mission — it's a small, mechanical
diagnostic-plumbing repair with no product-behavior change, in line with
the handoff doc's own guidance that "small mechanical repairs that unblock
the pipeline" go through direct commits while product-behavior changes go
through a mission.
