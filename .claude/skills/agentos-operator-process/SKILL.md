# Agent OS operator tools

Follow [AGENTS.md](../../../AGENTS.md) for scope, authorization, proof, and
completion. This file does not add operating rules.

`python3 tools/operator.py --help` describes the optional command helpers:

- `prove`: run focused tests and preserve their exit status.
- `land`: send the existing unpushed commits to `fastlane landclean`;
  `land --queue` appends them to the landing queue instead and returns.
- `drain`: land queued requests in order (one drainer) and write a
  result file per request under `<state root>/landing-queue/results/`.
- `audit`: inspect fetched `origin/main`.
- `answer`: submit a decision answer.
- `inspect`: read service and repository status.
- `preflight`: inspect the configured repair boundary.

Landing does not rewrite baselines or create extra commits. Reductions pass
under existing ceilings. Growth follows the bounded LOC exception in AGENTS.md;
growth outside that exception still requires the existing authorization.
Use the [deploy skill](../agentos-deploy/SKILL.md) when deployment is requested.
