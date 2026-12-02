---
title: Stabilization freeze and cloud move, October 2026
source: repo
kind: historical
corpus_status: historical
applies: planning
---

# Stabilization freeze and cloud move

Historical owner-decision record from 2026-10-06. It preserves the original
dates and rulings. Later owner decisions and the current `AGENTS.md` and
`docs/OPERATIONS.md` govern execution. Importing this record adds no new freeze
window or daily operator task; the hosted core now has a native nightly gate.

Owner decision (Brian, 2026-10-06, 14:30 PDT): "ok let's do that", in reply to the
diagnosis below and the five-point plan. This document records the decision, the
rules in force, and the exit criteria. It does not change code or policy by itself;
each enforcement step is named with its mechanism.

## Why

Between 22 September and 6 October, 398 commits landed on main (73 from missions),
with peaks of 60 to 74 a day. The focused deploy gate only runs the lanes a change
declares, so regressions in undeclared lanes stayed red for days
(test_planning_consistency from 3 to 6 October; test_prompt_registry pin;
hermetic allowlist; test_adapters under a credential-bearing shell). Everything
runs on one Mac that also runs the agents: the watchdog kills slow shards under
load, environment leaks break lanes, and Postgres cancels statements when the gate
and missions compete. Feature rate exceeded stabilization rate for two weeks, and
the cloud move stalled because the laptop never held still long enough.

## Rules in force from 2026-10-06

1. **Feature freeze, two weeks (through 2026-10-20).** Only these land on main:
   repairs that turn a red lane green, the persistent Linux core stages (plan
   2026-09-24), gate and autonomy fixes listed on #1168, and owner-directed
   routing changes. New product features wait.
2. **Full gate before claiming a day green.** The focused gate stays the per-landing
   gate (it is what the driver supports), but the operator runs the complete gate
   (`tools/test_gate.py`, every lane) against main once a day and records the
   result on #1168. Five consecutive green days end the freeze early; any red
   day resets the count. Mechanism: scheduled operator run until the deploy driver
   offers a full-gate mode.
3. **One landing path.** Missions only, landed through the fastlane merge or the
   mission's own delivery. No direct pushes to main except a red-lane repair that
   a mission cannot run (the containment-hazard class), and each such push is
   announced on #1168 first.
4. **Declare every lane.** Every test module in tests/gate_manifest.json must be
   named in agentos/architecture_modules.json focused_test_modules for at least one
   production module. A contract test enforces it so an undeclared lane cannot
   exist again. Mechanism: one mission.
5. **Linux core first.** The remaining cloud-core stages (roles, supervisor
   hardening, restore drill, B2 checkpoint uploader, cutover) are the only
   non-repair work. The gate moves to the Fly core as soon as the core runs the
   release gate; the laptop stops being the deploy host at cutover.

## Engine posture during the freeze

Codex quota returned 2026-10-06 afternoon; `gpt-6.1` and `gpt-6.1-sol` are not
offered to ChatGPT-account Codex, so the model stays `gpt-6-astra`. The latest
Grok replaces OpenCode as the class fallback (mission 01M49FZ5YY). Reviewer
eligibility stays codex and claude.

## Exit criteria

- Five consecutive daily full-gate runs green on main.
- Live equals main for five consecutive days with no manual deploy.
- Every gate lane declared (rule 4 landed and enforced).
- The Fly core runs the release gate and a restore drill from a B2 checkpoint.

## Open defects carried into the freeze (from #1168)

Findings 28 (landed), 35 (receipt validator now names the mismatch), 37 (shard
watchdog does not count child CPU), 39 (interrupted planning turn cannot be
reconciled), 40 (claude-executed guarded changes need a second eligible
reviewer; retry eligibility races the graph position).
