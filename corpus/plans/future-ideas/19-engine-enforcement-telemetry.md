---
title: Engine enforcement telemetry as mission evidence
source: 2026-10-26 improvement landscape delta
fetched: 2026-10-26
topics: governance, telemetry, policy, measurement, containment
kind: research
corpus_status: current
---

# Engine enforcement telemetry as mission evidence

Status: **dormant and not queued**

## Outcome

Collect the engine's own enforcement decisions for a mission run and record
them with the mission, so that "the policy held" becomes an observation
rather than an assumption.

Claude Code emits `claude_code.safety_event` for every tool call a
permission rule, managed policy, permission mode, hook, auto-mode
classifier, built-in safety check, static analysis, or the sandbox's network
proxy refused or prompted on, plus `hook_review` events when a hook blocks a
result or the end of a turn. Each event names the check (`category`), the
outcome (`decision`), the reason (`reason_code`), the settings file the rule
came from (`rule_source`), the permission mode in force, and the tool call
(`tool_use_id`). `tool_decision` adds `classifier_verdict` and
`permission_mode`.

The deliverable is three bounded things:

1. A mission-scoped summary: refusals and prompts per run, grouped by check
   and by settings source, joined to the mission through the run's
   `tool_use_id` values.
2. One monitor in `agentos/monitor_registry.py` that treats a run whose
   enforcement profile does not match its tier as a fault to surface — for
   example a mission that produced no `managed_policy` event in a tier that
   claims managed policy, or one whose refusals came from
   `localSettings` rather than from the authority Agent OS set.
3. The omission recorded honestly: a call refused because nobody could
   answer a prompt with no category emits **no** safety event, and must be
   counted as a `tool_decision` reject with no matching event. That is the
   unattended `-p` case missions run in, so a count of safety events is not
   a count of refusals.

## Boundaries

- Measurement and reporting only. No new gate, no change to policy
  evaluation, no change to what a mission may do.
- Read the engine's exported events. Do not instrument the engine, parse its
  transcript for decisions, or infer a decision from output text.
- The event's own attributes carry no command text, paths, host names, or
  tool names by design. Do not add `OTEL_LOG_TOOL_DETAILS=1` to a lane to
  enrich this report; a mission's commands are already recorded where they
  belong.
- An enforcement summary is evidence about a run, not a verdict on it. It
  does not gate landing until a measured baseline exists.
- Telemetry can be absent: a lane with telemetry disabled, or an engine
  before 2.1.307, emits nothing. Absence is unknown, never clean.

## Why now, and why it is not already covered

Governance Decay (arXiv:2606.22528, 2026-06-21) found violation rates of 0%
with a policy in context and 30% after compaction, and its correction path
asks for a measured violation rate. Agent OS has never had a way to produce
one, because the enforcement decision happened inside an engine run. From
2.1.307 (2026-10-21) the engine publishes it. Two independent sources, one
asking for the measurement and one supplying it.

This is not brief 11, which is about what context policy preserves, nor
brief 17, which pins descriptors and audits side channels. It is the
measurement both of those would be judged by. It touches no authorization
path, so it is a mission-sized change, not a safety-boundary one.

Primary sources: the `safety_event` and `tool_decision` schemas at
https://code.claude.com/docs/en/monitoring-usage (read 2026-10-26) and the
2026-10-26 delta note's "The engine publishes its enforcement decisions".

## Evidence update 2026-11-02

**The stream this brief is built on no longer exists.** Claude Code 2.1.312
(2026-10-27): "Changed Claude Code to stop sending the
`claude_code.safety_event` OpenTelemetry event". It shipped in 2.1.307 on
2026-10-21, so it was emitted for six days. Nothing in 2.1.313 to 2.1.316
restores it, and the monitoring page still documents the event in full,
including "Requires Claude Code v2.1.307 or later" — documentation and engine
disagree, and the documentation is stale. Verified 2026-11-02 in both the
dated docs changelog and the repository `CHANGELOG.md`.

The brief's first two deliverables are not buildable as written. Deliverable 1
grouped refusals "by check and by settings source", and deliverable 2 turned
on a run producing no `managed_policy` event or on refusals arriving from
`localSettings`. `category` and `rule_source` were the only published source
of both, and the monitoring page itself now points at an event the engine does
not send: `tool_decision.source` "doesn't indicate which of these sources
matched. To find which one refused a call, look for the Safety event with the
same `tool_use_id` and read its `category` and `rule_source`."

What a reduced version could still do, from `tool_decision` alone:

- Count rejects per run with `decision`, `tool_name`, `tool_use_id`,
  `tool_source`, and `request_id` (2.1.310) to join a call to its API
  response.
- Separate classifier outcomes with `classifier_verdict` (2.1.301) —
  `allow`, `block`, `no_verdict`, `unavailable` — remembering that a
  classifier failing partway through "can also end as `block`", so a partial
  outage reads as more blocks.
- In an unattended lane only, separate a personal-settings deny from the
  rest: in "Agent SDK or non-interactive `-p` sessions" a call matching a deny
  rule in personal settings reports `source: "user_reject"`, and a saved allow
  rule reports `user_permanent` or `user_temporary`, where an interactive
  session reports `config` for all three.

That is a count of refusals with almost no attribution. It does not answer the
Governance Decay question, which is about a policy's authority holding, so the
brief should stay dormant rather than shrink into a number that cannot be read.
Two further defects in the same window argue for waiting: auto mode reported a
call "as blocked, and listed it in `/permissions`, when its safety check gave
no verdict", and calls that auto mode, a deny rule or a PreToolUse hook
blocked "or that otherwise did not run" read "as if they ran in a collapsed
tool group" (2.1.314, 2026-10-30).

The transferable lesson is about dependency, not telemetry: an unversioned
vendor event is not a contract. Six days is the shortest life any fact in this
corpus has had.

Primary sources, read 2026-11-02:
https://code.claude.com/docs/en/monitoring-usage ,
https://code.claude.com/docs/en/changelog , and
https://raw.githubusercontent.com/anthropics/claude-code/main/CHANGELOG.md
