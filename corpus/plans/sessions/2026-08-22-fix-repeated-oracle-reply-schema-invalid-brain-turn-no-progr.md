---
title: Diagnose & fix repeated `oracle.reply_schema_invalid` / `brain.turn_no_progress` in Operator Brain
source: ~/.claude/plans/you-are-the-operator-shiny-donut.md (Claude Code plan-mode file, imported 2026-09-11)
fetched: 2026-08-22
topics: session plan, claude code, agent os
kind: historical
corpus_status: historical
status: session plan record; outcome and current status live in the graph, not here
---

# Diagnose & fix repeated `oracle.reply_schema_invalid` / `brain.turn_no_progress` in Operator Brain

## Context

The pasted Operator Brain turn (standing_intent `01M0AGYTBK68HTB9PSZTYT4Q81`, brain_epoch 2) is stuck cycling between
`operator_brain.continuation` (provider_retry / semantic_wait) and `operator_brain.turn_feedback` events, all carrying
`error_code: "oracle.reply_schema_invalid"` with `response_head: ""`. Twice already this has escalated to the terminal
`brain.turn_no_progress` ("Brain repeated the same rejected proposal and error; no action was taken and owner direction
is required."), each time recovering only when *something* eventually produced a valid `report_only` JSON. The intent
here was to find why the Claude-backed Oracle keeps failing to return valid JSON on this episode, and whether it's the
"known transient flake" the runbook (`corpus/notes/2026-08-19-operator-handoff.md:112-117`) says it is, or something
more structural.

## What the code does today

- `agentos/oracle/transport.py:546-629` (`ClaudeOracleTransport.run_turn`) shells out to the **full** `claude` CLI:
  `claude -p --output-format stream-json --verbose --setting-sources "" --strict-mcp-config --permission-mode plan
  [--effort <level>] [--model <model>]`, with the JSON schema appended as literal text at the end of the prompt
  ("Respond with ONLY a JSON object matching this schema — no prose, no code fences:\n<schema>").
- It reads the final `type=="result"` stream-json event's `result` string as `message`. `is_error` is already checked
  separately (raises the distinct `oracle.turn_reported_failure`), so that's not this bug.
- `message` then goes through the shared `_project_schema_checked_reply` (`transport.py:667-682`): if `extract_json`
  can't find a JSON object in `message` — including the trivial case of `message == ""` — it raises
  `oracle.reply_schema_invalid`. A parsed-but-schema-violating body raises the *same* code. There is no way to tell
  from the error code alone (or from `response_head`, which was empty in the observed events) whether the model wrote
  nothing, wrote prose, or wrote malformed JSON.
- `agentos/brain.py:_record_turn_feedback` (2573-2651) fingerprints `{error_code, error_detail, response_digest}`; an
  *immediately repeated* identical fingerprint escalates to terminal `brain.turn_no_progress` (two-strikes, not a
  configured retry count). `agentos/brain_transport_health.py` classifies both codes as "reasoning" failures, so this
  never counts toward transport failover — retry is the only designed recovery, matching the runbook's guidance.
- None of the last 5 commits (`9414ba15` … `6feb9817`) touched `agentos/brain.py`, `agentos/oracle/transport.py`,
  `agentos/brain_transport_health.py`, or `corpus/brain-doctrine.md` — this code path is unchanged, so a recent
  regression in *this repo* is not the explanation.

## Root cause (reproduced live in this session)

`--permission-mode plan` is not a minimal "text-completion" mode — it's the same interactive **Plan Mode** this very
Claude Code session is running under, with the full agentic harness attached: system reminders, the Explore/Plan/
ExitPlanMode workflow, subagent tools (Agent, Skill, Workflow, ToolSearch), and auto-memory. `--setting-sources ""`
and `--strict-mcp-config` only suppress project/user *settings* — they do not suppress this product-level scaffolding.

This session was handed the exact Brain doctrine prompt (same `_prompt()` construction: doctrine + standing_intent +
state + conversation_tail + action_vocabulary + turn_feedback) and, running under `--permission-mode plan`, it did
**not** emit the bare JSON object the doctrine demands — it launched Explore subagents and started writing a plan
file instead, exactly the kind of output that would fail `extract_json` and produce `oracle.reply_schema_invalid`
with an empty or non-JSON `result` string. This is a strong, reproducible explanation (not mere flakiness): whenever
the model's "be a careful planning agent" instincts win out over the doctrine's "respond with ONLY JSON" instruction,
the headless Oracle call comes back empty/invalid, and the runbook's "transient flake, retry works" framing is really
masking this collision.

## Recommended fix

1. **Verify directly**: run `claude -p --permission-mode plan --output-format stream-json --setting-sources ""
   --strict-mcp-config` from a terminal with a short representative Brain-style prompt (doctrine tail + "Respond with
   ONLY a JSON object…") and inspect the stream for system-reminder / Plan-Mode-workflow text leaking into context,
   and whether the model sometimes replies with prose/tool-use framing instead of bare JSON.
2. **Stop using `--permission-mode plan` for Oracle turns.** The Oracle doesn't need Plan Mode's file-writing
   restriction — it never uses tools that write files. Use a permission mode that doesn't carry the interactive
   Plan-Mode-workflow system prompt (e.g. `--permission-mode default` combined with denying all tool use, or whatever
   flag combination yields a pure single-shot text completion). Confirm via `claude --help` / CLI docs which mode
   avoids the workflow injection entirely.
3. If no CLI flag fully suppresses it, consider whether the Oracle should call a lower-level completion path (SDK/API)
   rather than shelling out to the full interactive `claude` binary, so the Oracle turn never carries agentic
   tooling/workflow scaffolding at all.
4. As a cheap interim mitigation alongside 1-3 (not a substitute): strengthen the trailing instruction appended in
   `transport.py:567-571` to explicitly rule out agentic behavior, e.g. add "Do not explore files, do not use tools,
   do not enter a planning workflow — your entire response must be the JSON object and nothing else." This won't fix
   the structural cause but may reduce frequency while 2-3 are worked.
5. Update `corpus/notes/2026-08-19-operator-handoff.md:112-117` once root-caused — replace "transient claude flake" with
   the actual mechanism, so future operators don't re-diagnose this from scratch.

## Files to touch (once out of plan mode)

- `agentos/oracle/transport.py` — `ClaudeOracleTransport.run_turn` argv construction (lines 553-560) and the trailing
  schema-instruction text (567-571).
- `corpus/notes/2026-08-19-operator-handoff.md` — correct the "transient flake" note.
- Possibly `tests/test_oracle_transport_schema_conformance.py` — add a regression test asserting the invocation no
  longer passes `--permission-mode plan` (or whatever flag is removed/changed).

## Verification

- Reproduce step 1 above manually first — do not change the flag blind.
- After changing the invocation, re-run `tests/test_oracle_transport_schema_conformance.py` and the Claude-specific
  regression test (`test_claude_wrong_shape_reply_regression`) to confirm nothing else depended on `plan` mode's
  restrictions.
- Watch the next few live Brain episodes (`recent_brain_provenance`) for `oracle.reply_schema_invalid` frequency
  dropping to ~0 outside genuine transport flakes.

## Not doing

- Not touching the retry/escalation logic in `agentos/brain.py` (`_record_turn_feedback`, two-strikes to
  `brain.turn_no_progress`) — it's working as designed and is the correct backstop regardless of root cause.
- Not emitting a raw `mission_actions` JSON reply to the pasted Brain turn from this session — this session's job was
  to diagnose the pipeline, not to act as a live Oracle replica; state.missions/planning_jobs/open_decisions were all
  empty anyway, so `report_only` was the only valid action for that turn regardless.
