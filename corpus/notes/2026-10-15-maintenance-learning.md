---
title: Evidence backed maintenance and instruction experiments
source: repo
fetched: 2026-10-15
topics: maintenance, evaluation, CI, instructions, retirement
kind: procedure
---

# Evidence backed maintenance and instruction experiments

Use `python3 tools/maintenance.py` to turn scoped, sanitized observations into
reviewable maintenance candidates. Reports are advisory. They do not retire
code, rewrite instructions, change model routing, or bypass release checks.
The APIs are available in `agentos/maintenance_ci.py`,
`agentos/maintenance_models.py`, `agentos/maintenance_retirement.py`, and
`agentos/maintenance_feedback.py`.

## CI savings and test failures

Read the existing native receipts directly on the core:

```sh
python3 tools/maintenance.py history --state-root /data/agentos --repository-identity github.com/btmerr/agent-os-v1 --days 7 --limit 200
```

This command reads bounded fixed deployment artifacts and validates the receipt,
candidate, repository and verdict association. It does not export the graph.
It emits CI and failure reports plus reusable `runs` and `records`. Each source
has a content digest. Initial attempts and reruns remain separate. Missing
receipts and invalid associations are unavailable evidence, rather than passes.
The window uses retained artifact modification time. Earlier overwritten
receipts and individual passing tests remain unobserved. Runner consumption and
subscription cost stay unknown. No savings fractions are invented.
Collections refuse above 10,000 module observations or an 8 MiB report. Reduce
the window or candidate limit rather than treating partial totals as complete.

`python3 tools/maintenance.py ci --input ci.json` expects:

```json
{
  "window_days": 7,
  "runs": [{"run_id": "run-1", "workflow_id": "verify", "source_ref": "ci:run-1", "runner_seconds": 600, "wall_seconds": 300}],
  "opportunities": [{"opportunity_id": "cache-dependencies", "run_ids": ["run-1"], "evidence_refs": ["profile:run-1"], "runner_savings_fraction": 0.2, "wall_savings_fraction": 0.1}]
}
```

These numbers are illustrative. Export complete runs from the selected CI
window; do not mix whole executions with their constituent jobs. Runner time
is total consumption; wall time is elapsed critical-path duration. Fractions
are proposed reductions to validate, not measured improvements. Overlapping
opportunities receive exclusive run allocation so totals do not double count.
Missing timing stays unknown; observed subtotals and coverage remain visible.

`python3 tools/maintenance.py flakes --input failures.json` expects a
`records` array. Each observation has `run_id`, `source_tree`, `environment`,
`test_id`, `source_ref`, and `outcome` (`pass` or `fail`). A failure also has
`failure_kind`: `assertion`, `infrastructure`, `code_defect`, or `unknown`.
Use a tree digest and an environment fingerprint, not a moving branch label.
Only comparable mixed assertion results become flake candidates. Cause labels
are hypotheses, and mixed causes remain unknown.

For a report's group index, preview a native repair request:

```sh
python3 tools/maintenance.py queue-proposal --input failures.json --group 0 --repo-root /path/to/checkout
```

Adding `--execute` calls the existing authenticated `queue_idea` tool once.
This appends an Idea; it does not start planning, approve work, or execute a
repair. Normal Mission and release authority still apply. The request includes
source references, frozen scope, root-cause requirements, and a validation plan
that retains assertions and rejects blind retries. An uncertain write is never
automatically retried; inspect the native backlog before retrying manually.

## Model and effort economics

`python3 tools/maintenance.py models --input models.json` takes `records` and
optional `minimum_tasks` (default 10). A record describes a complete task:
`task_id`, `task_class`, `model`, `effort`, `accepted`, `outcome_ref`,
`source_ref`, `intervention_count`, `costs_complete`, and `components`.
Acceptance references must point to observed acceptance/rejection, not an
agent's completion message.

Each component has a unique `component_id`, `phase`, `cost_kind`, and
`cost_usd`; `tokens` and `duration_seconds` are optional. Cost kinds are
`observed`, `estimated`, and `unknown` (null amount). Include planning, author,
review, repair, verification, integration, delivery, and infrastructure phases.
An absent phase needs an explicit unknown component. Use zero only when zero
is actually established. Include failed attempts in their task's components.

Reports keep estimates, observed charges, missingness, phase totals, and thin
samples separate. Unit costs include unsuccessful work. Comparisons are
observational within task classes and never change routing. API-equivalent
estimates are not subscription invoices.

## Retirement dossiers

`python3 tools/maintenance.py retirement --input retirement.json` takes
`candidates`, an explicit UTC `as_of`, and optional
`minimum_observation_days` (14) and `maximum_evidence_age_days` (1).

Each dossier has `candidate_id`, repository-relative `paths`, `owner`,
`source_commit`, `purpose`, and `evidence_refs`. Its `reference_scan` carries
`complete`, `indirect_names_checked`, `remaining_references`, and
`evidence_ref`. Its `historical_dependencies` lists remaining consumers. Its
`retirement_condition` contains `satisfied` and an evidence reference.

The `runtime` object includes `coverage_complete`, `observed_calls`,
`window_start`, `window_end`, `environments`, `deployed_commits`, and
`evidence_refs`. Production coverage must include the dossier's exact commit
and satisfy both observation length and freshness requirements.

Recovery, rollback, kill-switch, authorization, and historical-compatibility
purposes stay blocked by this screen. Historical consumers and unresolved
indirect names stay visible. A passing dossier is only `candidate_for_review`:
references have not been independently validated and no deletion is authorized.
Zero observed calls alone never establishes non-use. Graph history and epoch
mechanisms remain authoritative.

## Review feedback candidates

`python3 tools/maintenance.py feedback --input reviews.json` takes `reviews`
and optional `minimum_incidents` (at least 2). A record has `review_id`,
`task_family`, `source_ref`, `instruction_id`, `instruction_digest`,
`correction`, `proposal_kind` (`instruction` or `skill`), and `adjudication`
(`confirmed`, `rejected`, or `unknown`). Supply sanitized corrections, not raw
private transcripts.

Repeated retries within one task family do not count as independent incidents.
One source cannot masquerade as multiple families. Different instruction
versions remain separate, and a rejected judgment marks the proposal disputed.
Qualified candidates require controlled evaluation; they do not become rules,
skills, or new authority automatically.

## Instruction experiments

Use `python3 tools/maintenance.py instructions --help`, or the dedicated
`tools/instruction_experiments.py` CLI. It freezes a clean committed repository,
the original task, one exact AGENTS.md paragraph, one revision, declared
model/effort/harness/tool identity, and protected acceptance criteria.

```sh
python3 tools/maintenance.py instructions prepare --repo /path/to/clean/repo --task task.txt --instruction AGENTS.md --old original.txt --new revision.txt --identity identity.json --agent-command argv.json --acceptance-file verify.py --acceptance-criteria criteria.txt --output experiment.json
python3 tools/maintenance.py instructions run --experiment experiment.json --output results.json --execute
python3 tools/maintenance.py instructions compare --experiment experiment.json --results results.json
```

`identity.json` must contain `model`, `effort`, `harness_version`, a versioned
`tools` list, and an immutable `image` such as
`local-agent@sha256:<64 hexadecimal digits>`. `argv.json` is an argv array
whose executable is supplied by that image. The image must already be
installed; execution does not pull it. The driver receives
`/input/request.json`, containing the task and declared identity. It may write
`.agentos-observation.json` with `identity`, `tool_calls`, `tokens`, `cost_usd`,
and `interventions`. These observations are agent-reported, not confirmed
provider identity or billing.

The CLI supports offline agents in digest-pinned Docker containers only.
It requires a local Unix-socket Docker endpoint and refuses remote daemons.
Its default scratch root is a private directory under `~/.cache`; use
`run --scratch-root /path/to/private/docker-shared-directory` when the daemon
needs a different shared path. That directory must already exist, be owned by
the current user, and have mode 0700. Each arm gets a fresh cleaned subdirectory.
Containers deny network, omit host credentials and Docker sockets, drop
capabilities, and bound time, output, memory, CPU, and process count. The agent
can write only its disposable workspace and temporary space. The operator's
verifier runs separately with a read-only candidate at `/workspace`; the
verifier script receives that path as its first argument. Protected verifier
code is never mounted into the agent's container.

Every repeat starts from a fresh copy. Results retain initial/final candidate
digests, acceptance identity, process results, measurements, and missingness.
Reports remain inconclusive for single-task experiments and never promote
changes, including safety-related changes. Evaluate held-out task families and
retain safety obligations before adoption.

Online subscription CLI replay is explicitly refused by this runner. The Python
runner interface permits a separately authorized and qualified native runner;
it does not itself establish credential/network containment. No live model
trial or Docker security assessment is implied by the fixture proof.

### Native read-only replay

`tools/instruction_native.py` provides a separate `run-native` adapter. It uses
an existing registered Claude worker through the native Oracle transport. The
placement guard checks its pinned image and budget. The adapter refuses a busy
worker, creates no Machine, and preserves existing runs. The worker's normal
read-only filesystem and provider-scoped network boundary remain in force. Its
subscription login stays on the worker. Credential transport does not prove
credential isolation.

Prepare a text-only experiment with `agent_command` set to
`["/usr/local/bin/agentos-readonly-oracle"]`. Declare the worker image, exact
model, effort, and observed CLI version. Its `tools` array must contain, in order:

1. `agentos-native-readonly-oracle.v1`
2. `protected-verifier:` followed by an installed digest-pinned Python image.
3. `native-runner-source:` followed by the SHA-256 of `tools/instruction_native.py`.

The runner freezes its bridge source for all cells and checks that identity on
the core. Acceptance code never crosses to the core or provider. The final
answer is retained and placed in `.native-response.txt`. The independent local
Docker verifier sees a read-only candidate, no credentials and no network.

```sh
python3 tools/maintenance.py instructions run-native --experiment experiment.json --output results.json --worker fly-claude --verifier-image python@sha256:<digest> --scratch-root /path/to/private/docker-shared-directory --execute
```

This qualifies read-only answer replay, not writable coding missions. Model
identity comes from the CLI init event; effort records the requested argv,
not proof of provider computation. Tokens and tool calls come from the scrubbed
CLI transcript. Subscription cost remains unknown. Comparisons remain advisory
and inconclusive without held-out tasks. Never change acceptance after a failed
trial to turn it into a pass.

## Proof and operation

The focused tests use inline observations, disposable repositories, an injected
task runner, and a real protected verifier subprocess. They make no provider
calls, execute no live Docker trials, and write no production state. Run them
through `tools/operator.py prove` with `tests.test_maintenance_ci`,
`tests.test_maintenance_models`, `tests.test_maintenance_retirement`,
`tests.test_maintenance_feedback`, `tests.test_maintenance_tool`, and
`tests.test_instruction_experiments`.

Use the existing approval and release path for every resulting code, instruction,
policy, and tool change. This implementation creates no new standing grants.
