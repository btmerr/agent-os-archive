# Operator runbooks

One file per operator task. Each says when to use it, the steps, and how to
verify the result, and records the date the steps last worked. Commands named
here are real: `tests/test_runbooks.py` fails when a runbook names a
`tools/operator.py` command, a tool, or a repository path that does not exist,
and when a runbook is missing from this index.

Rule: a hand repair of Agent OS lands with a new or updated runbook, or a test
that makes the repair unnecessary. If a step repeats, make it a command in
`tools/operator.py` and point the runbook at it.

Where other knowledge lives:

- What Agent OS can do, and which modules and tests prove it: `docs/FEATURES.md`
  (rendered from `agentos/feature_registry.py`).
- Whether each feature works today: `python3 tools/feature_status.py`.
- Rules learned from incidents, and what enforces each: `docs/RULES.md`.
- Reference for the core, release, policy and backups: `docs/OPERATIONS.md`.

## Runbooks

| Task | Runbook |
| --- | --- |
| Pause the Brain and the drain, and resume | [pause-and-resume-agent-os.md](pause-and-resume-agent-os.md) |
| Land a direct fix on main | [land-a-direct-fix.md](land-a-direct-fix.md) |
| A Build's pre-landing merge gate failed | [failed-merge-gate.md](failed-merge-gate.md) |
| Ask a Build's planner to re-plan | [replan-a-build.md](replan-a-build.md) |
| Answer or clear cards with the agent token | [answer-cards.md](answer-cards.md) |
| Runs are lost on Fly workers | [lost-fly-runs.md](lost-fly-runs.md) |
| Log Codex in again on a Fly worker | [fly-worker-engine-login.md](fly-worker-engine-login.md) |
| The worker or Brain seems stuck | [worker-stack-dump.md](worker-stack-dump.md) |
| The core release is held or failed | [release-hold.md](release-hold.md) |
| Query the core database | [core-database-query.md](core-database-query.md) |
| The factory report behind /pulse is stale | [stale-factory-report.md](stale-factory-report.md) |
| A Build sits in VERIFYING with no progress | [stuck-verification.md](stuck-verification.md) |
| Agent OS is archived: what is kept, and how to start it again | [archive-and-restart-agent-os.md](archive-and-restart-agent-os.md) |
