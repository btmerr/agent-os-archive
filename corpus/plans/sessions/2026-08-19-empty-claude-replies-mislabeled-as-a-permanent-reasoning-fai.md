---
title: Fix: empty Claude replies mislabeled as a permanent reasoning failure
source: ~/.claude/plans/you-are-the-operator-polymorphic-lake.md (Claude Code plan-mode file, imported 2026-09-11)
fetched: 2026-08-19
topics: session plan, claude code, agent os
kind: historical
corpus_status: historical
status: session plan record; outcome and current status live in the graph, not here
---

# Fix: empty Claude replies mislabeled as a permanent reasoning failure

## Context

The Operator Brain turn in this session's context shows a repeated,
unrecovered failure loop: every attempt dies with `oracle.reply_schema_invalid`
and an empty `response_head`, and after exactly one repeat the episode is
terminalized as `brain.turn_no_progress` with the report "Brain repeated the
same rejected proposal and error; no action was taken and owner direction is
required." No mission action is ever taken, and (per the code) no owner
attention decision is raised either — the loop just goes quiet.

Root cause, confirmed by reading the code directly (line numbers below are
`origin/main`; **the local checkout at `agent-os-v1` is 30 commits behind
`origin/main`** and is missing the whole `agentos/brain_transport_health.py`
module entirely — this must be pulled before any of this work lands):

1. **`agentos/oracle/transport.py:666` `_project_schema_checked_reply`** is
   the single funnel every transport (Claude, Codex, ...) uses to validate a
   final reply against the turn's JSON schema. It catches the inner
   `OracleError` from `extract_json` (`transport.py:283`, which actually
   raises `oracle.reply_not_json` with `detail=text[:200]`) and re-raises a
   bare `OracleError("oracle.reply_schema_invalid")` **with `detail=None`**,
   via `raise ... from None` (line 678). An empty string, garbled prose, and
   valid-JSON-wrong-shape all collapse into one identical, detail-free error.

2. **`ClaudeOracleTransport.run_turn`** (`transport.py:~608-624`) sets
   `message = event["result"]` from the `claude -p --output-format
   stream-json` event stream whenever that value is a string — including
   `""`. The `oracle.final_message_missing` guard only fires when `message is
   None`, so an all-empty Claude reply sails past it straight into
   `_project_schema_checked_reply("", schema)` and dies as
   `oracle.reply_schema_invalid`. This matches the observed symptom exactly:
   `response_head: ""`, `response_head_truncated: false`.

3. **`agentos/brain.py:3956-3961`**, the batch-turn caller of
   `_run_model_turn`, catches any `Exception` and calls
   `_record_turn_feedback(exc, None, ...)` — passing **`None`** as
   `response`, not the actual (empty) reply. `_response_text(None)` → `""`.

4. **`agentos/brain.py:2445` `_record_turn_feedback`** builds a fingerprint
   from `(error_code, error_detail, response_digest)`. Since step 1 always
   gives `error_detail=""` (detail was discarded) and step 3 always gives
   `response_digest=digest("")`, **every empty-reply failure hashes
   identically to the previous one** — so `repeated=True` fires after just
   one repeat, not after a genuine pattern of stuck reasoning.

5. **`agentos/brain_transport_health.py:41-47`** (`_REASONING_ORACLE_CODES`,
   on `origin/main` only) explicitly buckets `oracle.reply_schema_invalid` as
   a *reasoning* failure — "the model's reply, not the transport, was the
   problem" — and `_handle_transport_failure`
   (`agentos/brain.py:2525-2544`) forces `class="reasoning"` whenever
   `repeated` is `True`, which returns immediately: no streak, no failover,
   no owner attention decision.

6. This directly contradicts the operator's own recorded field knowledge —
   `corpus/notes/2026-08-19-operator-handoff.md:111`: **"`oracle.reply_schema_invalid`
   is a transient claude flake. Plain retry works."** The code currently
   treats it as a permanent, un-retryable, un-escalatable content loop; the
   operator's lived experience says otherwise.

Net effect: an empty provider reply — a transport flake, not a reasoning
failure — is classified in a way that guarantees it can never self-heal via
retry-with-fresh-session or transport failover, and terminalizes after one
repeat with no owner-facing signal. This is a live production issue, not
speculative: it is happening in the current session's board state right now.

## Approach

Pull `origin/main` first (30 commits ahead of local HEAD; this brings in
`agentos/brain_transport_health.py` and the associated Brain failure-feedback
machinery this fix builds on). Then make three surgical changes:

### 1. Distinguish "empty reply" from "malformed/mismatched reply" in the schema funnel

`agentos/oracle/transport.py:666`, `_project_schema_checked_reply`: before
calling `extract_json`, check for an empty/whitespace-only message and raise
a new code, `oracle.reply_empty`, instead of falling through to the generic
`oracle.reply_schema_invalid`. Keep the existing `oracle.reply_not_json` /
`oracle.reply_schema_invalid` paths for genuinely non-JSON or schema-mismatched
replies (do not merge these back together — that was the bug `e7b30056`
already fixed once, for the opposite direction: silent acceptance).

```python
def _project_schema_checked_reply(message: str, schema: dict | None) -> dict | None:
    if schema is None:
        return None
    if not message.strip():
        raise OracleError("oracle.reply_empty")
    try:
        parsed = extract_json(message)
    except OracleError as exc:
        raise OracleError("oracle.reply_schema_invalid", exc.detail) from None
    if not _schema_valid(parsed, schema):
        raise OracleError("oracle.reply_schema_invalid")
    return parsed
```

Also stop discarding `exc.detail` from `extract_json` in the non-empty,
non-JSON case (`oracle.reply_not_json`'s `text[:200]`) — thread it through so
a real malformed-but-nonempty reply keeps enough detail to fingerprint
distinctly from other malformed replies, rather than always hashing to `""`.

### 2. Pass the real response through to `_record_turn_feedback`

`agentos/brain.py:3956-3961`: the batch-turn `except Exception as exc:`
handler currently passes `None` for `response`. Change it to reconstruct
whatever partial info is available — at minimum thread `exc.detail` through
so `_response_text`/`_sanitized_response_head` reflect the actual failure
content instead of always collapsing to `""`. This makes the
`_record_turn_feedback` fingerprint in step 4 of the diagnosis actually
distinguish "two different empty-reply attempts happened to fail the same
way" from "the model returned literally byte-identical prior content" —
which is the intent the module's own docstring already states
(`brain.py:2451`: "Persist one pre-effect failure and make repeated
no-progress terminal").

### 3. Move `oracle.reply_empty` out of the reasoning bucket

`agentos/brain_transport_health.py:41-47`, `_REASONING_ORACLE_CODES`: do
**not** add `oracle.reply_empty` to this set. Leaving it out means
`classify_brain_turn_failure` (`brain_transport_health.py:73-`) falls through
to the generic `transport` bucket for an empty reply, which means:

- it counts toward the durable per-transport `consecutive_failures` streak
  (`record_transport_turn_outcome`), so genuinely repeated empty replies from
  one transport (e.g. Claude flaking three times in a row) now correctly
  reach `TRANSPORT_FAILURE_THRESHOLD` and raise an owner-facing attention
  Decision plus attempt failover — the self-healing path the module was
  built for but that currently can never fire for this failure mode.
- update the module's docstring/comment block (lines 34-39) to note the split:
  reasoning bucket = "the model produced content and it was wrong shape";
  transport bucket now additionally covers "the model produced no content at
  all," which the operator's own field note already treats as transient.

Leave `_handle_transport_failure`'s `if repeated: classification["class"] =
"reasoning"` override (`brain.py:2534-2535`) as-is — a genuinely repeated
*identical* empty-reply fingerprint (same code, same detail, same digest)
should still terminalize the episode locally after N repeats rather than loop
forever; the fix in steps 1-2 is what prevents the fingerprint from
falsely matching after a single attempt, and step 3 gives the *non-repeated*
empty-reply case a path to transport-health tracking and failover before it
ever gets to "repeated."

## Files to change

- `agentos/oracle/transport.py` — `_project_schema_checked_reply` (~line 666)
- `agentos/brain.py` — batch-turn exception handler (~line 3956-3961)
- `agentos/brain_transport_health.py` — do not add `oracle.reply_empty` to
  `_REASONING_ORACLE_CODES` (~line 41-47); update the adjacent comment
- `tests/test_brain_transport_health.py` — add a
  `classify_brain_turn_failure` case for a `_FakeError("oracle.reply_empty")`
  asserting `class == "transport"` (mirrors the existing
  `test_generic_exit_failure_is_transport` pattern already in this file)
- `tests/test_brain.py` — add a regression test for
  `_project_schema_checked_reply`/`_record_turn_feedback` interaction:
  two consecutive *different* empty-reply attempts (or empty vs. malformed)
  must not fingerprint-match and terminalize after one repeat
- `corpus/notes/` — optionally add a short dated note cross-referencing
  `2026-08-19-operator-handoff.md:111` now that the code matches the
  operator's documented understanding

## Verification

1. `git pull` / fast-forward to `origin/main` first; confirm
   `agentos/brain_transport_health.py` exists locally before editing.
2. `python3 -m unittest tests.test_brain_transport_health tests.test_brain` —
   hermetic, no spawned processes; covers the classification and
   fingerprint-collision fix directly.
3. Add and run a focused unit test that calls
   `_project_schema_checked_reply("", some_schema)` and asserts it raises
   `OracleError` with `code == "oracle.reply_empty"` (not
   `oracle.reply_schema_invalid`).
4. Re-read `corpus/notes/2026-08-19-operator-handoff.md:111` after the fix to
   confirm the code's classification now matches: an empty/transport-shaped
   reply is retryable and can escalate to failover, not a silent terminal
   reasoning loop.
5. Do not attempt to reproduce the live loop against the running Brain
   process from this session — that mutates shared operator state; the unit
   tests above are the correct verification surface for this fix.
