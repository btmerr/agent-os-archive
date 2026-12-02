---
title: Fix: `ClaudeOracleTransport` hardcodes `--permission-mode plan`, which silently starves Brain turns
source: ~/.claude/plans/you-are-the-operator-swift-lovelace.md (Claude Code plan-mode file, imported 2026-09-11)
fetched: 2026-08-22
topics: session plan, claude code, agent os
kind: historical
corpus_status: historical
status: session plan record; outcome and current status live in the graph, not here
---

# Fix: `ClaudeOracleTransport` hardcodes `--permission-mode plan`, which silently starves Brain turns

## Context

Brian pasted a raw Operator Brain turn payload into this session — the exact
prompt body `ClaudeOracleTransport` sends to `claude -p` for a Brain
planning/action turn. The pasted `recent_brain_provenance` showed two
consecutive turns failing with `oracle.reply_schema_invalid`, both with
`"response_head": ""` (the underlying claude session returned no final text
at all), and a `turn_feedback` of "Brain repeated the same rejected proposal
and error; no action was taken and owner direction is required" — i.e. the
Brain is currently wedged in a loop that needs owner intervention, which is
this diagnosis.

This session is itself running under Plan Mode: on Turn 1 it arrived with a
"Plan mode is active... this supersedes any other instructions" wrapper that
forbids emitting a bare final answer and instead requires writing a plan file
and ending the turn via `ExitPlanMode`/`AskUserQuestion`. That is not a
coincidence — it reproduces the exact failure signature above. This proves
the root cause: `--permission-mode plan` doesn't just restrict tools to
read-only, it activates the Claude Code CLI's full interactive plan-authoring
workflow, which actively fights the Oracle's "respond with ONLY a JSON object
… no prose, no code fences" instruction. A model under that workflow either
writes a plan file / calls `ExitPlanMode` instead of answering, or — as
happened twice in the provenance log — produces empty final output. The
`ClaudeOracleTransport` docstring ("planning turns in plan mode (read-only)")
shows this flag was chosen because "plan" sounded like a synonym for
"read-only," not because the author wanted the plan-authoring UX.

Two supporting facts, found while investigating:
- `agentos/oracle/transport.py:621-624` — `run_turn` only raises
  `oracle.final_message_missing` when `result is None`. An empty string
  passes through as `message = ""` and gets misreported downstream as
  `oracle.reply_schema_invalid` (line 667-682), the same code used for a
  genuinely malformed reply. This is why the real cause (no output at all)
  was hidden behind a generic schema error.
- `corpus/clis/claude.md` (the vendored, verified `claude --help` text) does
  not document `--permission-mode` at all, and `tests/test_cli_conformance.py`
  has conformance tests for the codex/grok/kimi/muse argv builders but none
  for claude's. This flag has never been checked against real CLI help text,
  so nothing caught the mismatch between intent (read-only) and actual effect
  (interactive plan-authoring workflow).

`agentos/runner/claude.py:79-83` (the executor adapter, a separate code path)
already solves the equivalent problem correctly: it uses
`--permission-mode acceptEdits` plus an explicit `--allowedTools`/
`--disallowedTools` pair to get "auto-approved, tool-scoped" behavior without
invoking plan mode. `corpus/clis/claude.md:38-41,80-83` confirms
`--allowedTools`/`--disallowedTools` are real, documented flags.

## Approach

In `agentos/oracle/transport.py`, `ClaudeOracleTransport.run_turn`
(argv built at line 553-558):

1. Drop `--permission-mode plan`.
2. Replace it with an explicit tool restriction that keeps the turn
   read-only without engaging plan mode: `--disallowedTools
   Edit,Write,NotebookEdit` (block mutation) plus whatever bypass is needed
   so allowed tools (Bash/Read/Grep for grounding) don't hang waiting on an
   interactive approval that can never come in headless `-p` mode — mirror
   the executor's proven pattern (`--permission-mode acceptEdits` is wrong
   here since it implies edits are fine; use `--dangerously-skip-permissions`
   from `corpus/clis/claude.md:71`, which the docs confirm bypasses
   confirmation prompts, combined with the `--disallowedTools` allowlist so
   mutating tools are structurally refused regardless of approval).
3. Update the docstring at line 532-535 to describe the actual mechanism
   (disallowed-tools read-only, not plan mode) so a future reader doesn't
   reintroduce the same mistake.
4. Apply the same fix to `GrokOracleTransport` at transport.py:477 only if
   the investigation below shows grok's CLI has the same plan-mode side
   effect — grok is currently not in the working Oracle rotation (per
   `corpus/notes/2026-08-19-operator-handoff.md`: "kimi, grok, and opencode
   fail it"), so don't touch it blind; leave a note instead if unconfirmed.
5. Separately, make the empty-result case diagnosable on its own: in
   `run_turn` (line 621-624), treat `message == ""` distinctly from a
   present-but-invalid reply — raise a distinct `OracleError` (e.g.
   `oracle.final_message_empty`) instead of letting it fall through to the
   generic `oracle.reply_schema_invalid` path. This is a small, separate
   change so the next time a transport returns nothing, it's visible
   immediately instead of requiring the kind of multi-step trace this turn
   needed.

## Critical files

- `agentos/oracle/transport.py:532-629` — `ClaudeOracleTransport`, the fix.
- `agentos/oracle/transport.py:667-682` — `_project_schema_checked_reply`,
  where the empty-vs-invalid distinction should be made.
- `agentos/runner/claude.py:79-83` — existing correct pattern to mirror.
- `tests/test_oracle_transport_schema_conformance.py`,
  `tests/test_planning_jobs.py:1184-1340`,
  `tests/test_adapters.py:328+` (`ClaudeOracleTransportDriftTest`) — existing
  tests over this transport; extend them to assert the new argv (no
  `--permission-mode plan`, correct `--disallowedTools`) and to cover the
  empty-result error path.
- `tests/test_cli_conformance.py` / `corpus/clis/claude.md` — consider adding
  a claude conformance test analogous to the codex/grok/kimi/muse ones so
  this class of drift (flag not checked against real `--help` output) can't
  recur silently.

## Verification

1. Unit tests: run the targeted modules above
   (`python3 -m unittest tests.test_oracle_transport_schema_conformance
   tests.test_planning_jobs tests.test_adapters`) — hermetic, no live CLI.
2. Live smoke test (needed because the sandboxed shell in this session has no
   `claude` binary on PATH — confirm with the real executable path Agent OS
   configures): run the new argv against a trivial prompt + schema and
   confirm (a) no plan-mode system reminder appears anywhere in the
   transcript, (b) a mutating tool call is refused rather than silently
   allowed, (c) the `result` stream event contains non-empty JSON matching
   the schema.
3. Once the fix lands, watch the next live Brain turn (or manually replay
   the wedged `standing_intent_id` `01M0AGYTBK68HTB9PSZTYT4Q81` turn) to
   confirm it stops reproducing `oracle.reply_schema_invalid` with an empty
   `response_head`.
