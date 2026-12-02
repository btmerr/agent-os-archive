---
title: Fix: Operator Brain false 'turn_no_progress' halt
source: ~/.claude/plans/you-are-the-operator-synthetic-lantern.md (Claude Code plan-mode file, imported 2026-09-11)
fetched: 2026-08-19
topics: session plan, claude code, agent os
kind: historical
corpus_status: historical
status: session plan record; outcome and current status live in the graph, not here
---

# Fix: Operator Brain false "turn_no_progress" halt

## Context

The Operator Brain (`agentos/brain.py`) has been repeatedly halting with
`brain.turn_no_progress`, requiring owner direction, after just two
`oracle.reply_schema_invalid` failures in a row (see this turn's
`conversation_tail` / `recent_brain_provenance`: three separate
"Brain repeated the same rejected proposal and error" stops against the
`claude` transport, each preceded by two `oracle.reply_schema_invalid`
attempts with an empty `response_head` and an identical
`response_digest: sha256:12ae32cb...` across turns).

Two independent root causes converge to produce this false collapse.
Both are confirmed by direct reads of the current source (not inferred):

**Bug A — fence-stripping mismatch (all 6 providers).**
`agentos/oracle/transport.py:666-681` (`_project_schema_checked_reply`) is
the single shared reducer every transport (Codex, Grok, Claude, OpenCode,
Kimi, Muse — call sites at lines 406/407, 522-528, 624, 738-743, 791-797,
870-878) funnels its reply through. It calls `extract_json()`
(`transport.py:272-283`), which IS fence-tolerant (raw text, then
` ```json ... ``` ` regex, then brace-scan — `_json_candidates`,
`transport.py:286-308`) — but the parsed/stripped result is **discarded**;
each call site constructs `OracleTurn(message=<raw un-stripped variable>)`
regardless. Downstream, `agentos/brain.py:1843-1849` (`_parse_turn`) runs
a plain `json.loads` with no fence tolerance. So if a model wraps valid
JSON in code fences (despite the "no prose, no code fences" instruction
at `transport.py:567-569`), the transport-level check passes but the
literal fenced text is what brain.py tries to parse — and fails.

**Bug B — turn_no_progress false positive (the actual halt trigger).**
`agentos/oracle/transport.py:34-38` (`OracleError.__init__`) and
`transport.py:678`/`680` — both `oracle.reply_schema_invalid` raise sites
carry **no detail**. `agentos/brain.py:3752-3761` — the exception handler
around `_run_model_turn` — calls
`self._record_turn_feedback(exc, None, ...)`, hardcoding `response=None`
regardless of what the model actually sent. In
`_record_turn_feedback` (`brain.py:2286-2361`), the failure fingerprint is
`sha256({error_code, error_detail, response_digest})`
(`brain.py:2305-2309`), where `error_detail` comes from `error.detail`
(always `None` for this error) and `response_digest` comes from
`_response_text(response)` (always `""` because `response` is hardcoded
`None`). Result: **any two consecutive `oracle.reply_schema_invalid`
failures produce an identical fingerprint**, even if the model's replies
were completely different — `brain.py:2310-2315` treats that as "brain
repeated the same rejected proposal" and halts as `turn_no_progress`
after only 2 attempts, which is exactly the observed pattern.

Fixing Bug A likely stops most instances from occurring at all; fixing
Bug B ensures that when a *fixable, distinguishable* schema failure still
happens, the brain gets useful feedback and doesn't falsely halt after
two attempts. Both are needed — Bug A is the likely proximate cause here,
Bug B is what turns any transient reply hiccup into an owner-blocking
halt.

## Fix

### 1. `agentos/oracle/transport.py` — carry clean JSON text + real error detail/response

- `_json_candidates` stays untouched. Factor a small generator,
  `_parsed_json_candidates(message)`, that yields
  `(raw_candidate_text, parsed_dict)` pairs in the same preference order
  `extract_json` already uses; reimplement `extract_json` on top of it
  with an unchanged public signature/behavior (so
  `tests/test_extract_json.py` needs no edits).
- Add a `_schema_diff(value, schema, path="$")` helper next to
  `_schema_valid` (`transport.py:631-663`) that returns a short,
  human-readable first-mismatch string (missing/extra required keys,
  wrong type, enum mismatch, nested path) — diagnostic only;
  `_schema_valid` remains the sole pass/fail authority.
- Rewrite `_project_schema_checked_reply` (`transport.py:666-681`) to
  return `(clean_text, parsed)` on success (or `None` when no schema),
  and on failure raise `OracleError("oracle.reply_schema_invalid", detail, response=message)`
  where `detail` is either "reply is not JSON: <200-char excerpt>" or the
  `_schema_diff(...)` string.
- Add a keyword-only `response: str | None = None` field to
  `OracleError.__init__` (`transport.py:34-38`) — additive, no existing
  call site passes a 3rd positional arg, so this is backward compatible.
- Update all 6 `run_turn` call sites to use the returned clean text as
  `OracleTurn.message` when a check ran (falling back to the original
  message otherwise). The Codex path (`transport.py:405-407`) builds its
  `OracleTurn` before the check and must use `dataclasses.replace` since
  `OracleTurn` is a frozen dataclass (`transport.py:138-144`) — add
  `replace` to the existing `from dataclasses import dataclass` import.

This closes Bug A for every provider at one shared boundary (also
incidentally fixes the identical unguarded-`json.loads` pattern in
`agentos/brain_eval.py:621`, with zero changes needed there).
`agentos/brain.py:_parse_turn` is intentionally left alone — every real
brain call site already passes a schema, so it will only ever see
already-clean JSON; it stays as a defensive fallback for the test
`RawTransport` double.

### 2. `agentos/brain.py` — thread the real response into turn feedback

- `brain.py:3756-3761`: change
  `self._record_turn_feedback(exc, None, ...)` to
  `self._record_turn_feedback(exc, getattr(exc, "response", None), ...)`.
  No other change is needed — `_record_turn_feedback` already reads
  `error.detail` (`brain.py:2300`) and derives `response_digest` from
  whatever `response` it's given (`brain.py:2303-2304`). Once transport
  attaches a real `.detail` and `.response` to `oracle.reply_schema_invalid`,
  both fingerprint components differ across genuinely distinct replies,
  so two different bad replies no longer collapse into a false
  `brain.turn_no_progress`. For exceptions without a `.response` attribute
  (e.g. `BrainError("brain.transport_unavailable", ...)`), the `getattr`
  degrades to `None` exactly as today — no behavior change there.

### 3. Tests (hermetic, targeted — no full suite)

**`tests/test_oracle_transport_schema_conformance.py`** — extend the
existing `TRANSPORTS`-keyed conformance matrix (this file already runs
identical checks across all 6 transports and has a precedent
`test_claude_wrong_shape_reply_regression`):
- New test: feed a ` ```json\n{...}\n``` `-fenced valid reply through each
  transport and assert `turn.message` round-trips via `json.loads` with
  the fence markup gone (regression for Bug A, all providers).
- New test: feed a non-JSON reply and assert `exc.detail` is non-empty
  and `exc.response` equals the original raw text.
- New test: feed a reply missing a required key and assert the missing
  key name appears in `exc.detail`.

**`tests/test_brain.py`** — follow the file's existing conventions
exactly (confirmed by reading `test_transient_provider_failure_retries_from_durable_feedback`,
`brain.py:1915-1942`): use `self.brain(...)` (returns
`brain, service, transport`, defined at `test_brain.py:355`), then
monkeypatch `transport.run_turn` directly (as the existing transient-failure
test does at `:1918-1928`) to raise two **distinct**
`OracleError("oracle.reply_schema_invalid", detail=..., response=...)`
instances on successive calls instead of a generic `RuntimeError`. Add
new test `test_two_distinct_schema_invalid_replies_do_not_collapse_to_no_progress`
near `test_repeated_identical_gate_error_stops_as_no_progress`
(`test_brain.py:1760-1779`, the direct precedent for the collapsing
behavior), asserting via `brain.run_progress_turn()` twice that both
attempts report `status == "retryable"` and the second's `code` is NOT
`"brain.turn_no_progress"`. This test can only pass once both the
`OracleError(response=...)` constructor change and the `brain.py`
plumbing change are in place, making it a true end-to-end lock for Bug B.

### 4. Verification (hermetic, per project doctrine — targeted lanes only)

```
python3 -m unittest tests.test_oracle_transport_schema_conformance tests.test_extract_json tests.test_brain
```

## Files touched

- `agentos/oracle/transport.py`
- `agentos/brain.py`
- `tests/test_oracle_transport_schema_conformance.py`
- `tests/test_brain.py`
