# Agent OS

**A multi-model system for planning, executing, reviewing, and delivering code changes—with a record of what actually happened.**

Agent OS explored a practical question: can a system around coding agents turn a request into a verified change with less supervision and better outcomes than an ordinary agent session?

The implementation grew to include provider integrations, isolated worktrees, verification workers, review and approval flows, Git delivery, durable execution history, and web and mobile interfaces. This archive preserves that engineering work, its tests, and the decisions behind it.

> **Project development stopped on November 29, 2026.** This is a cleaned source snapshot for study, not a maintained product distribution. Individual mechanisms produced useful results; the full platform did not demonstrate enough benefit to justify its operating burden. The experiments and their limitations are published separately.

[Explore the code](#explore-the-code) · [What we learned](#what-we-learned) · [Experiments](#experiments-and-evidence) · [Reading and running the archive](#reading-and-running-the-archive)

## What the system did

A user supplied an outcome. Agent OS planned the change, selected coding engines, tracked execution, checked the resulting work, and handled delivery under the configured permissions.

| Capability | What was implemented |
| --- | --- |
| Planning and requirements | Conversations that produced scoped plans, verification commands, and approval decisions; larger work could be represented as dependent Builds. |
| Multiple model providers | Separate planning, execution, and review roles, with adapters for providers including Codex, Claude, Grok, Kimi, Muse, and OpenCode. |
| Managed execution | Git worktrees, detached process supervision, local and remote worker paths, cancellation, output capture, and recorded outcomes. |
| Verification and review | Real verification commands, change-impact analysis, candidate-bound evidence, and model review with correction paths. Which checks ran depended on policy and execution route. |
| Permission and delivery | Approval bound to a particular action, scope, and relevant state; draft pull requests, merge preparation, and authorized merge paths. |
| Durable history and recovery | PostgreSQL-backed state and history, recorded questions and answers, tool interrupts, handoff summaries, and recovery checkpoints. |
| User interfaces | A web workspace, command-line and terminal interfaces, an HTTP API, an MCP interface, and a native iPhone/iPad app. |
| Repository knowledge | Module and feature maps, file-purpose records, searchable project documentation, and usage and operational reporting. |

These are implemented areas to inspect, not a claim that every feature was complete or every provider and host was equally qualified. The [feature registry](docs/FEATURES.md) records both capabilities and gaps, including a dated roadmap audit.

### A change through the system

A typical guarded change moved through:

1. **Request and plan.** Define the requested behavior, writable scope, and evidence needed.
2. **Authorization.** Record the applicable approval and its consequential inputs.
3. **Execution.** Run the selected coding agent in a worktree and retain its output.
4. **Verification and review.** Execute the relevant checks and inspect the candidate against the request.
5. **Correction or delivery.** Preserve findings for another attempt, or prepare the pull request and authorized merge.
6. **Observation.** Record the result and distinguish a proposed action, a completed command, and delivered work.

The implementation also has faster routes and recovery states. This is a conceptual flow, not one universal state sequence. A draft PR, a merged change, and a verified deployed result are different outcomes.

In the code, an **Idea** is requested work, a **Build** is a planned unit of change represented by a `Mission`, and a **Run** is an execution attempt. The [glossary](docs/GLOSSARY.md) translates the remaining product and implementation terms.

## Architecture

```mermaid
flowchart LR
    Clients["Web, CLI, MCP, iOS"] --> Core["Planning and orchestration"]
    Core --> Workers["Provider adapters and workers"]
    Workers --> Checks["Verification and review"]
    Checks --> Delivery["Pull requests and authorized merges"]
    Checks -->|Correction| Core
    Core <--> State["PostgreSQL state and history"]
    Workers -.-> Artifacts["Run output and evidence artifacts"]
    Checks -.-> Artifacts
```

The core is Python. PostgreSQL is the native write authority in this snapshot; SQLite remains in read-only graph snapshots and some derived local stores. The browser interface uses web assets under `agentos/web/`, and the native app uses SwiftUI.

The main boundaries are:

- **Orchestration:** planning, admission, state transitions, and the operator loop in [`agentos/service.py`](agentos/service.py), [`agentos/oracle/`](agentos/oracle/), and [`agentos/brain.py`](agentos/brain.py).
- **Execution:** provider-specific launch and stream handling behind [`EngineAdapter`](agentos/runner/adapter.py); process lifetime handled by the [supervisor](agentos/runner/supervisor.py).
- **Storage:** native writes in [`agentos/storage/`](agentos/storage/); shared graph types and snapshot reading in [`agentos/graph.py`](agentos/graph.py).
- **Interfaces:** [HTTP API](docs/AGENT_API.md), [MCP transport](docs/MCP.md), [web workspace](agentos/web/), and [iOS app](apps/ios/).

The graph preserves versioned records and relationships. Operational state and derived caches have different lifecycles. Those distinctions matter when studying recovery, performance, or the limits of an audit claim.

## Explore the code

Read a focused implementation beside its tests before tracing the entire service.

| If you are interested in… | Start here | Tests and examples |
| --- | --- | --- |
| Integrating coding providers | [Adapter contract](agentos/runner/adapter.py), [Codex](agentos/runner/codex.py), [Claude](agentos/runner/claude.py), [usage parsing](agentos/runner/usage.py) | [Adapter tests](tests/test_adapters.py) |
| Running and cancelling work | [Process tracking](agentos/runner/process.py), [supervisor](agentos/runner/supervisor.py), [worktrees](agentos/runner/worktrees.py) | [Process tests](tests/test_codex_process.py), [Git inspection tests](tests/test_git_inspection.py) |
| Knowing what a check established | [Verification](agentos/runner/verify.py), [test-impact selection](agentos/test_impact.py), [Git observations](agentos/git_inspection.py) | [Test-impact cases](tests/test_test_impact.py) |
| Approvals and interrupted actions | [Approval bindings](agentos/approval_binding.py), [tool interrupts](agentos/tool_interrupts.py) | [Binding tests](tests/test_approval_binding.py), [interrupt tests](tests/test_tool_interrupts.py) |
| Inspecting history without trusting narration | [Artifact recorder](agentos/flight_recorder.py), [context accounting](agentos/context_bill.py), [handoff summaries](agentos/handoff_summary.py) | [Recorder tests](tests/test_flight_recorder.py), [handoff tests](tests/test_handoff_summary.py) |
| Preserving recoverable state | [Recovery checkpoints](agentos/storage/recovery_checkpoint.py), [native graph](agentos/storage/project_graph.py) | [Checkpoint tests](tests/test_recovery_checkpoint.py) |
| Making a large repository understandable | [Impact map](agentos/impact_map.py), [file-purpose lookup](tools/file_purpose.py), [feature registry](agentos/feature_registry.py) | [Impact-map tests](tests/test_impact_map.py), [file-purpose tests](tests/test_file_purpose.py) |
| Human and agent control surfaces | [Server](agentos/server.py), [MCP implementation](agentos/mcp.py), [native app](apps/ios/) | [API reference](docs/AGENT_API.md), [MCP reference](docs/MCP.md) |

These are starting points for understanding or evaluating an extraction. They are not independently packaged libraries. Some depend on the wider service and storage model, and provider behavior may have changed since the snapshot.

## What worked and what is worth studying

**Execution history made performance diagnosable.** Recorded stage transitions let us separate time spent planning, coding, verifying, reviewing, and merging. That exposed repeated verification rather than attributing all delay to the model. The [stage-by-stage investigation](https://github.com/btmerr/agent-os-retrospective/blob/main/05-where-the-time-went.md) includes the measurements and limits.

**Precise evidence reuse removed repeated work.** A merge path reran commands even when their results still applied. After a repair, one follow-up merge took 15 seconds, beside an earlier 4.1-minute average. That was one follow-up, not a sustained new average. The useful idea is to define the inputs that make a result reusable.

**Reproducing runtime conditions led to substantial repairs.** One query took 35.6 seconds on the application path and 54 milliseconds after a query-shape change. The investigation depended on using the application's permissions rather than a privileged diagnostic role. This was a result for that query and environment. See the [operating incidents](https://github.com/btmerr/agent-os-retrospective/blob/main/06-production-stories.md).

**Review found defects outside the benchmark.** A rejected date implementation passed all 62 hidden date checks while review identified additional behavior differences. A passing score did not settle whether the candidate met the complete requirement. The [candidate results](https://github.com/btmerr/agent-harness-trials/blob/main/RESULTS.md#14-agent-os-with-the-smallest-model-as-builder) retain the reasons for refusal.

**Some contracts remain useful even when the platform does not.** Identifying the action an approval covers, keeping missing telemetry distinct from zero, preserving interrupted work, and separating source evidence from model narration are concrete design problems with code and tests here.

Useful component behavior does not establish that the surrounding platform was necessary. Conversely, a platform that did not earn its cost can still contain engineering worth learning from.

## What we learned

These are the practices I would carry into a smaller system:

| Conclusion | What to do differently |
| --- | --- |
| Start with the simplest credible workflow. | Compare a capable single session, a second look, and a simple role sequence before adding orchestration infrastructure. |
| Review needs a repair path. | Give the builder the violated requirement, a reproducing example, expected behavior, and a check that confirms the correction. |
| Measure the complete outcome. | Count delivered work, unresolved defects, valid refusals, elapsed time, and help supplied by outside operators or scripts. |
| Context should serve a decision. | Supply relevant source and constraints at the point of planning or recovery; test that use rather than equating documentation coverage with better results. |
| Predictable blockers should appear early. | Check known environment and delivery requirements before a long run, then evaluate the actual candidate when it exists. |
| Automation creates lifecycle obligations. | Name the owner, closing condition, cancellation behavior, and recovery path for durable tasks and temporary resources. |
| Verification needs an applicability rule. | Reuse a passing result only while its relevant inputs still match; preserve uncertainty for missing or interrupted checks. |
| A scheduled feature must keep operating. | Observe an ordinary later cycle and distinguish fresh output, fresh inputs, and actual notification delivery. |

These are lessons and recommended practices, not a claim that every proposed improvement received a controlled evaluation.

## Experiments and evidence

The evidence is split across three repositories:

| Repository | What it contains |
| --- | --- |
| **[agent-os-archive](https://github.com/btmerr/agent-os-archive)** | This cleaned implementation snapshot, tests, reference documents, and historical project records. |
| **[agent-harness-trials](https://github.com/btmerr/agent-harness-trials)** | Requests, scorers, result files, and methodology for sequential jq changes, trap tasks, and real-issue pilots. |
| **[agent-os-retrospective](https://github.com/btmerr/agent-os-retrospective)** | Accounts of the experiments, performance work, incidents, and decisions. |

Read the [results and caveats](https://github.com/btmerr/agent-harness-trials/blob/main/RESULTS.md) together. Comparisons differed in reference-tool access, shared memory, hardware, model roles, and retry behavior. Some cells were single runs or incomplete pilots. Scoring separate candidates is not equivalent to measuring one integrated result.

The practical decision was to stop developing the full platform because its demonstrated benefits did not justify its operating burden. The evidence does **not** establish that orchestration never helps, that every review block was wrong, or that a test score captures all software quality.

The companion reports have their own publication history. This README does not present unpublished follow-up numbers as if they were already in the public results.

## Reading and running the archive

For source inspection:

```sh
git clone https://github.com/btmerr/agent-os-archive.git
cd agent-os-archive
```

For a guided reading order:

1. [Feature map and recorded gaps](docs/FEATURES.md).
2. One implementation-and-test pair from [the code guide](#explore-the-code).
3. [API contract](docs/AGENT_API.md), [invariants](docs/INVARIANTS.md), and [threat model](docs/SECURITY_THREAT_MODEL.md) for the relevant boundary.
4. [Historical notes, research, and reviews](corpus/README.md) for the reasoning behind the implementation.

The code declares **Python 3.12 or later**. Native storage and many integration tests require PostgreSQL; the historical gate used PostgreSQL 18. Other dependencies and optional features are in [`pyproject.toml`](pyproject.toml). Provider execution requires the corresponding tools and authentication.

This export is not a turnkey reproduction of the original environment. Some tests refer to material removed during publication, infrastructure identifiers are placeholders, and older documents may describe superseded behavior. The [installation guide](docs/INSTALL.md), [operations reference](docs/OPERATIONS.md), and [runbooks](docs/runbooks/README.md) are preserved historical documentation, not a claim that a clean clone has been qualified against today's providers.

To study the experiments, start with the trial repository's own instructions and limitations rather than trying to reconstruct the full service.

## About this public copy

This repository began as a cleaned snapshot of the private project's main branch, covering work from July 17 to November 29, 2026. It does not include the private repository's full Git history or original runtime data.

Publication removed or replaced private identifiers, material involving other people's projects, reference images, screenshots, and generated design assets. Some historical links therefore cannot resolve. See [PUBLIC_COPY.md](PUBLIC_COPY.md) for the export boundaries.

There is **no project-wide license file**. The source was published for reading and study; third-party files may carry their own license notices.

Created and directed by **[Brian Merritt](https://github.com/btmerr)**. AI agents wrote most of the code and helped with investigation, experiments, and documentation. The archive makes that work and its tradeoffs available for inspection.
