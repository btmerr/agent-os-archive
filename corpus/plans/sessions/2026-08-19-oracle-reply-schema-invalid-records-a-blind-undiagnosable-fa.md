---
title: Fix: `oracle.reply_schema_invalid` records a blind, undiagnosable failure
source: ~/.claude/plans/you-are-the-operator-fluffy-lamport.md (Claude Code plan-mode file, imported 2026-09-11)
fetched: 2026-08-19
topics: session plan, claude code, agent os
kind: historical
corpus_status: historical
status: session plan record; outcome and current status live in the graph, not here
---

# Fix: `oracle.reply_schema_invalid` records a blind, undiagnosable failure

## Context

The pasted Operator Brain transcript shows a claude turn stuck in a repeat
loop: attempt 1 fails with `oracle.reply_schema_invalid` and is retryable;
attempt 2 fails with the *same* code and immediately escalates to
`brain.turn_no_progress` ("Brain repeated the same rejected proposal and
error; no action was taken and owner direction is required"), even though
`response_head` is `""` and `response_head_truncated` is `false` on every
attempt. Nobody — not the owner, not the Brain's own self-correction
prompt on the next turn — can see what the model actually replied with.

Root cause, traced end to end:

1. `_project_schema_checked_reply` (`agentos/oracle/transport.py:666-681`)
   raises `OracleError("oracle.reply_schema_invalid")` at both its raise
   sites (line 678, when `extract_json` fails, and line 680, when the
   parsed JSON doesn't match schema) **without a `detail` argument**. The
   raw `message` text the transport parsed is available locally but is
   never attached to the exception, so it is lost the instant the
   exception is raised.
2. That exception propagates unmodified through `run_turn` →
   `_launch_provider_turn` → `_run_model_turn` (`agentos/brain.py:2148`),
   which has no `except OracleError` handler of its own — a bare
   `except Exception:` at line 2173 only exists for the "retry with a
   fresh thread" path and does not touch or preserve the raw text either.
3. The caller (`agentos/brain.py:3752-3761`) catches the exception with
   `except Exception as exc:` and calls
   `self._record_turn_feedback(exc, None, ...)` — the `response` argument
   is **hardcoded `None`** because there is no `turn` object to pass (the
   assignment `turn, refusal = self._run_model_turn(...)` never
   completed).
4. Inside `_record_turn_feedback` (`agentos/brain.py:2286-2361`):
   - `raw_detail = getattr(error, "detail", None)` → `None` (per step 1),
     so `detail` falls back to `_sanitized_response_head(str(error))`,
     which is just the code string `"oracle.reply_schema_invalid"` (an
     `OracleError` with `detail=None` stringifies to its code alone —
     `transport.py:34-38`). This becomes the persisted `error_detail`.
   - `response_head = _sanitized_response_head(response)` with
     `response=None` → `""` always (`_response_text(None)` returns `""`
     at `brain.py:412-417`).
   - **Worse than blind diagnostics**: the dedup fingerprint at
     `brain.py:2305-2309` hashes `{error_code, detail, response_digest}`.
     Since `detail` is always the bare code string and `response_digest`
     is always `sha256("")` for this failure class, **any two occurrences
     of `oracle.reply_schema_invalid` produce an identical fingerprint**,
     regardless of whether the model's two bad replies were different
     mistakes. That's why attempt 2 immediately reads as "repeated" and
     escalates to `brain.turn_no_progress` — the false-escalation is a
     direct consequence of the lost detail, not evidence the model
     actually repeated itself.
   - `response_head` also feeds the `rejected_response_head` field placed
     in the next turn's prompt (`turn_feedback.rejected_response_head` in
     the transcript, also `""`), so even the model's own self-correction
     instruction ("Re-read the fresh state and do not repeat the rejected
     proposal") can't tell it what was rejected.

`corpus/notes/2026-08-19-operator-handoff.md:111-112` currently documents
this as "a transient claude flake, plain retry works" — that's the
observed workaround, not a fix, and the transcript shows it doesn't
reliably work (it escalated to owner-required after 2 attempts).

## Fix

Two files, minimal and precise — attach the raw text once, at the source,
and let the existing plumbing in `brain.py` carry it through (that
plumbing — `raw_detail`/`detail`/fingerprinting — already exists and
already does the right thing *when* `.detail` is populated, per the
`BrainError` path at `brain.py:3768-3776`, which works correctly today).

1. **`agentos/oracle/transport.py:666-681`** — `_project_schema_checked_reply`:
   attach `message` as the `OracleError` detail at both raise sites:
   ```python
   except OracleError:
       raise OracleError("oracle.reply_schema_invalid", message) from None
   if not _schema_valid(parsed, schema):
       raise OracleError("oracle.reply_schema_invalid", message)
   ```
   This is the single choke point every transport (Codex, Grok, Claude,
   OpenCode, Kimi, Muse) funnels through (per the PR #663 unification
   note at the top of this function), so the fix lands for every provider
   at once.

2. **`agentos/brain.py:3756-3761`** — the exception path in the turn
   driver: instead of hardcoding `response=None`, pass through whatever
   raw text the exception carries, so `response_head`/`response_digest`
   are populated the same way `detail` now is:
   ```python
   except Exception as exc:
       return self._record_turn_feedback(
           exc, getattr(exc, "detail", None), disposition="retryable",
           ...
   ```
   For exceptions with no `.detail` (e.g. `BrainError("brain.transport_unavailable", ...)`,
   which also has a `.detail`-carrying convention — verify during
   implementation that this doesn't change behavior for other exception
   types raised in this path, only that it stops discarding detail when
   present), this remains `None` exactly as before — no behavior change
   for other failure classes, only this one gets its text surfaced.

Everything else in `_record_turn_feedback` (sanitization, redaction,
truncation, fingerprinting, escalation logic) is already correct and
untouched — the bug is purely that the raw text never reached it.

## Regression tests

Follow the existing patterns exactly — same fixtures, same run command.

- **`tests/test_oracle_transport_schema_conformance.py`**
  (`OracleTransportSchemaConformanceTest`, pattern at lines 176-226): add
  a test alongside `test_non_json_reply_rejected_for_every_transport` /
  `test_missing_key_rejected_for_every_transport` that asserts the raised
  `OracleError.detail` equals (or contains) the original raw reply text,
  e.g.:
  ```python
  def test_reply_schema_invalid_carries_raw_detail_for_every_transport(self):
      for name in TRANSPORTS:
          with self.subTest(transport=name):
              with self.assertRaises(OracleError) as ctx:
                  self._run(name, "not json at all", SCHEMA)
              self.assertIn("not json at all", str(ctx.exception.detail))
  ```
  Add one more for the schema-mismatch path using `'{}'` against `SCHEMA`
  (mirrors `test_missing_key_rejected_for_every_transport`).
  Run: `python3 -m unittest tests.test_oracle_transport_schema_conformance`

- **`tests/test_brain.py`** (`ScriptedTransport` stub at lines 28-64,
  pattern at `test_repeated_identical_gate_error_stops_as_no_progress`,
  lines 1760-1776): add a test that scripts a transport reply that is
  valid JSON but fails `BATCH_SCHEMA` twice with *different* invalid
  bodies (e.g. `{"wrong": "shape-1"}` then `{"wrong": "shape-2"}`), drives
  two turns, and asserts:
  - the first `operator_brain.turn_feedback` event's `response_head` is
    non-empty and contains a recognizable fragment of the scripted reply
    (proves the diagnostics fix).
  - the second turn's event has a **different** `feedback_fingerprint`
    from the first (proves two distinct bad replies no longer collapse
    into a false `brain.turn_no_progress` escalation) and
    `status != "failure"` / `code != "brain.turn_no_progress"`.
  As a companion, keep/adapt a case with the *same* invalid body raised
  twice and confirm it still correctly escalates to
  `brain.turn_no_progress` on the second attempt — the dedup logic itself
  is correct and must keep working for genuinely repeated failures.
  Run: `python3 -m unittest tests.test_brain`

## Verification

1. `python3 -m unittest tests.test_oracle_transport_schema_conformance`
2. `python3 -m unittest tests.test_brain`
3. Read the diff once more for the `brain.py:3756-3761` change to confirm
   no other exception type's `_record_turn_feedback` call changes
   observable behavior (only `.detail`-carrying exceptions gain a
   populated `response`).
