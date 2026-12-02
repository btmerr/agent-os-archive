---
title: Agent session analyzer market research and build plan
source: Primary vendor documentation, public repositories, practitioner reports, research papers
fetched: 2026-10-28
reverify: 14
topics: session analysis, coding agents, harnesses, observability, evaluation, performance, product strategy
kind: research
corpus_status: current
applies: planning
---

# Agent session analyzer market research and build plan

Build a fast, private analyzer that helps a company decide **what to change about its agent workflows, why, and whether the change worked**. Start with coding agents, where commits, tests, reviews, and releases provide useful external evidence. Preserve a general event and outcome model so support, research, and operations agents can follow.

The market is crowded and more advanced than a simple tracing comparison suggests. DX, Faros, Tuneloop, Braintrust, and LangSmith already cover meaningful parts of this proposal. Cross-agent logs, cost charts, automatic recommendations, and links to pull requests are insufficient differentiation on their own. The opportunity is a better integrated product: fast local analysis, reliable accounting, clear evidence, low effort to adopt, and measured improvements on the customer's own work.

The product promise should be: **Find the agent workflows that waste time or need help. Show the evidence. Test a better approach. Keep what works.**

This is a research and implementation proposal. Product capabilities below are based on current documentation and source inspection, not a hands-on comparison of commercial products. Performance figures for the proposed analyzer are acceptance targets. No new analyzer, customer deployment, or model experiment was implemented during this research.

## What the company should get

The weekly result should be a short list of decisions, with evidence behind each one:

- Which task types should use each model, harness, effort setting, or tool configuration?
- Which recurring failures should engineering fix first?
- Where do people spend time rescuing, steering, or reviewing agent work?
- Which instructions, skills, and tools help on comparable work?
- Where does delegation help, and where does it duplicate work or add delay?
- What did accepted work actually cost, including failed attempts and review?
- Did a change improve quality, cost, or completion time on new work?

Developers also need immediate personal value: find a previous solution, explain an expensive run, understand a failed handoff, and export a small evidence bundle. Platform teams need comparisons and repeatable tests. Engineering leaders need trustworthy trends and a record of decisions that paid off.

The initial customer hypothesis is a company with 50–500 engineers, at least two agent tools, repeated agent workloads, and someone responsible for agent enablement or developer infrastructure. This segment is a starting hypothesis, not demonstrated demand. Smaller agent-heavy teams may be better early partners because they can supply examples and change workflows quickly.

## Market findings

### Direct competitors and close substitutes

| Product | Documented capabilities | Implication for this product |
| --- | --- | --- |
| **DX AI Code Insights** | Captures sessions across several coding tools. Links sessions to issues, PRs, and deployments. Shows interaction evaluations, tools, skills, and model-fit suggestions. Transcript access has separate controls. | A close enterprise competitor. We must prove faster diagnosis or more reliable intervention and experiment measurement. [Agent sessions](https://docs.getdx.com/reports/agent-sessions/), [integrations](https://docs.getdx.com/ai-code-insights/agent-integrations/) |
| **Faros** | Connects agent sessions and token spend to engineering outcomes. Describes optimization of model-plus-harness routes using tasks derived from a company's completed work. | The closest strategic overlap. “Cost per verified outcome” and company-specific route optimization are already part of its pitch. [Outcome measurement](https://www.faros.ai/solutions/ai-coding-roi), [route optimization](https://www.faros.ai/blog/ai-route-optimization) |
| **Jellyfish** | Links AI adoption and autonomous-agent activity with delivery metrics. Its newer offerings address review capacity and workflow bottlenecks. | Competes for the engineering leader's budget. Useful results must reach beyond faster code generation. [Claude dashboard](https://jellyfish.co/platform/claude-code-dashboard/), [product update](https://jellyfish.co/newsroom/jellyfish-advances-developer-and-agent-productivity-insights-for-the-ai-native-sdlc/) |
| **Tuneloop** | Local analysis of Claude Code, Codex, OpenCode, and Pi. PR and feature attribution, cost, autonomy labels, recurring rework, and recommendations. Optional model enrichment. | The most relevant local baseline. Its published example takes minutes with enrichment; that is not a fair comparison with static parsing. Compare both modes separately. [Source and architecture overview](https://github.com/tuneloop/tuneloop) |
| **Entire CLI** | Records agent sessions alongside Git checkpoints and commit links. Supports several harnesses. | A valuable source of explicit lineage and a potential distribution competitor. Import its records rather than requiring a second checkpoint mechanism. [Repository](https://github.com/entireio/cli), [session architecture](https://github.com/entireio/cli/blob/main/docs/architecture/sessions-and-checkpoints.md) |
| **Native Claude Code analytics** | Provides usage, contribution metrics through GitHub integration, exports, and OpenTelemetry monitoring. Some contribution capabilities depend on plan and retention settings. | Basic adoption and contribution reporting will be bundled by vendors. [Analytics](https://code.claude.com/docs/en/analytics), [monitoring](https://code.claude.com/docs/en/monitoring-usage) |
| **Native Codex reporting** | Offers adoption and activity reporting, plus optional local OpenTelemetry exports for requests, errors, prompts, approvals, and tool results. | Use supported telemetry alongside historical imports. Distinguish telemetry capabilities by client and version. [Official reporting guidance](https://learn.chatgpt.com/docs/enterprise/work-admin-faq#can-unusual-behavior-failures-or-usage-spikes-be-detected-quickly) |

These capabilities overlap heavily. The initial sales claim cannot be that other products only count tokens. The winning claim must come from a direct trial: less time to a correct diagnosis, a more useful change, or a better measured outcome at lower operating cost.

### Observability and evaluation platforms

| Product | Relevant strengths | Build decision |
| --- | --- | --- |
| **Langfuse** | Tracing, sessions, datasets, experiments, coding-agent integrations, API/MCP access, and ClickHouse-backed analytics. | Support import/export. Avoid rebuilding a general prompt-management suite. [Coding agents](https://langfuse.com/agents), [Claude integration](https://langfuse.com/integrations/developer-tools/claude-code) |
| **Braintrust** | Patterns discovers recurring behavior with supporting traces. Loop assists investigations and creates evaluation artifacts. Topics groups traces. Session-level evaluation and SQL are supported. | A direct competitor to automatic diagnosis and the improvement loop. The proposed product needs better coding-workflow evidence or deployment simplicity. [Patterns, Topics, and Loop](https://www.braintrust.dev/blog/patterns-topics-loop-faq) |
| **LangSmith** | Tracing, evaluations, and Insights reports that categorize usage and failure patterns. Reports can also ingest external conversation histories. | Treat semantic batch reports as an established feature. Instant factual results and useful follow-through need separate proof. [Insights documentation](https://docs.langchain.com/langsmith/insights) |
| **Arize Phoenix** | Coding-harness tracing, evaluation, experiments, and trace analysis. Its MCP tools offer bounded, read-only SQL. | Evaluate its capture adapters and interchange formats. Do not assume the server has a permissive redistribution license. [Coding-harness tracing](https://arize.com/blog/open-source-coding-agent-tracing/), [SQL interface](https://arize.com/blog/phoenix-mcp-sql-code-mode/) |
| **Opik** | Open tracing, evaluation, test-case creation, production monitoring, and prompt optimization. | A credible integration or evaluation backend. [Documentation](https://www.comet.com/docs/opik/) |
| **MLflow** | Coding-agent integrations include Claude Code and Codex. Claude capture includes nested subagents, skill usage, timing, and costs. | Existing MLflow customers should be able to use their current collection path. [Claude integration](https://mlflow.org/docs/latest/genai/tracing/integrations/listing/claude_code/) |
| **W&B Weave / CoreWeave Agent Lens** | Agent tracing, custom scorers, evaluation, feedback, and versioning. Current docs describe Agent Lens as Weave's successor for agent tracing. | Another existing source to support; avoid assuming the product names or interfaces are static. [Current documentation](https://docs.coreweave.com/products/wandb/weave) |
| **AgentOps** | Agent and framework instrumentation, traces, debugging, and self-hosting documentation. | Useful source of runtime events for agents beyond coding. [Documentation](https://docs.agentops.ai/v2/introduction) |
| **Helicone and Portkey** | Request observability, costs, sessions or traces, and gateway-oriented controls. | Useful for provider-call evidence. Gateway records alone do not establish whether downstream work was accepted. [Helicone](https://www.helicone.ai/), [Portkey](https://portkey.ai/docs/product/observability) |

Low-priced observability already exists. On the research date, Langfuse listed a free tier and a $29/month Core plan with usage limits and overages. Braintrust listed free usage and a $249/month Pro plan with additional usage charges. Their billing units differ, so these are entry-price references, not comparable total-cost estimates. A premium analyzer must earn its price through decisions and measured value. [Langfuse pricing](https://langfuse.com/pricing), [Braintrust pricing](https://www.braintrust.dev/pricing)

### Open projects worth using or learning from

| Project | What it provides | Recommendation |
| --- | --- | --- |
| **ccusage** | Local usage and cost estimates across many harnesses. The current repository uses Rust. | Use as an accounting baseline and inspect adapter edge cases. Check exact dependency and file licenses before reusing code. [Guide](https://ccusage.com/guide/), [license](https://github.com/ccusage/ccusage/blob/main/LICENSE) |
| **Inspect Scout** | Pattern and model scanners, transcript import, human-label validation, multi-agent handling, compaction support, and parallel scans. | Strongest candidate for optional deep-analysis workers. Keep it outside the instant query path. MIT license verified. [Documentation](https://meridianlabs-ai.github.io/inspect_scout/), [license](https://github.com/meridianlabs-ai/inspect_scout/blob/main/LICENSE) |
| **AgentPlay** | Local session maps and replay across multiple coding tools. Its export format omits message content and retains selected structural metadata. | Study the metadata-only user experience and compare source coverage. Apache-2.0 is stated in the repository. [Repository](https://github.com/Entelligence-AI/agentplay) |
| **CASS** | Local cross-agent history search, structured CLI output, and search/index lifecycle management. | A useful search comparator. Its license includes an OpenAI/Anthropic restriction, so do not treat it as ordinary MIT or select it as an embedded dependency. [Repository](https://github.com/Dicklesworthstone/coding_agent_session_search), [license](https://github.com/Dicklesworthstone/coding_agent_session_search/blob/main/LICENSE) |
| **OpenSearch Agent Health** | Local cross-agent dashboards, tool analytics, cost estimates, and remote-server aggregation. | A useful baseline for deterministic reports. Its adapter documentation has source-specific gaps; validate actual supported versions. [Coding-agent analytics](https://github.com/opensearch-project/agent-health/blob/main/docs/CODING_AGENT_ANALYTICS.md) |
| **AgentLens by QJ-Chen** | Local Claude/Codex session search, hierarchy, replay, and usage analytics. | Shows how much basic session browsing is already available. [Repository](https://github.com/QJ-Chen/agentlen) |
| **Tuneloop** | Local enrichment, outcome links, and recommendation processors under MIT. | Inspect reusable contracts and attribution rules before writing equivalents. A wholesale fork is not the default architecture. [License](https://github.com/tuneloop/tuneloop/blob/main/LICENSE) |

Langfuse's current license makes its non-enterprise portions MIT and names separately licensed enterprise directories. Phoenix's server uses Elastic License 2.0, including restrictions on offering substantial functionality as a hosted service. These distinctions matter if this becomes a commercial product. Opik's repository metadata identifies Apache-2.0; inspect the exact component and release selected for reuse. [Langfuse license](https://github.com/langfuse/langfuse/blob/main/LICENSE), [Phoenix license](https://github.com/Arize-ai/phoenix/blob/main/LICENSE), [Opik repository](https://github.com/comet-ml/opik)

## What practitioners and research add

Public reports are useful design evidence. They do not establish how common a problem is across companies, and a closed issue does not prove the current release still has that defect.

| Evidence | Product lesson |
| --- | --- |
| ccusage reports describe repeated content blocks counting the same response more than once, and forked histories counting old usage again. Both cited issues were closed when checked. | Deduplication must understand provider requests and harness lineage. A generic message hash is insufficient. Turn these failure shapes into compatibility fixtures. [Response blocks](https://github.com/ccusage/ccusage/issues/1934), [forked sessions](https://github.com/ccusage/ccusage/issues/1780) |
| A Tuneloop user asks to retain agent identity when logs from separate environments are collected together. Another asks for useful outcomes without PRs. | Host, agent role, and work-item identity must survive import. Outcomes must support direct commits, artifacts, and explicit acceptance. [Agent identity](https://github.com/tuneloop/tuneloop/issues/106), [non-PR work](https://github.com/tuneloop/tuneloop/issues/67) |
| A CASS user reports that concurrent ingestion prevents a new search generation from completing on a live archive. The issue was open when checked. | Test indexing while data grows. Keep a consistent searchable generation available with explicit freshness. The report is not a reproduced benchmark here. [Issue](https://github.com/Dicklesworthstone/coding_agent_session_search/issues/530) |
| Simon Willison documents useful material in session logs and the risk of historical logs expiring. | Show retention and coverage before presenting historical trends. An empty result may mean missing history. [Log retention](https://simonwillison.net/2025/oct/22/claude-code-logs/), [recovering work](https://simonwillison.net/2026/feb/19/recovering-lost-code/) |
| Hamel Husain recommends inspecting real failures, building application-specific evaluations, and validating model judges against human labels. | Learn the customer's failure taxonomy from examples. Generic scores should not substitute for diagnosis. [Evaluation guidance](https://hamel.dev/blog/posts/evals-faq/) |
| AISI and Meridian Labs provide a seven-step transcript-analysis workflow with scanner validation. | Every semantic detector needs a purpose, labelled examples, measured errors, and a reproducible version. [AISI workflow](https://www.aisi.gov.uk/blog/a-pipeline-for-transcript-analysis-using-inspect-scout) |
| Anthropic's agent-evaluation guidance distinguishes a transcript from the resulting state of the environment. | “The agent said it finished” and “the requested result exists” must be different fields. [Agent evaluation](https://www.anthropic.com/research/demystifying-evals-for-ai-agents) |
| TraceLab describes roughly 4,300 real coding sessions, with long contexts, variable tool latency, and imperfect cache reuse. | Benchmark realistic long tails. Prioritize tool output, repeated context, and the timing of human interaction. Its workload is not a representative sample of all companies. [Paper](https://arxiv.org/abs/2606.30560) |
| AgentRx studies failure localization using an annotated set of 115 failed trajectories and evidence-backed constraint checks. | Treat cause identification as a measured capability. Keep suspected cause separate from confirmed cause. [Paper](https://arxiv.org/abs/2602.02475) |
| Clio groups conversation facets into themes and uses privacy controls around aggregated results. | Use tenant-specific clustering and small-group suppression for company summaries. Those controls do not make raw transcripts harmless. [Research](https://www.anthropic.com/research/clio) |
| A recent preprint demonstrates trace tampering in several local agent harnesses. | Local imports are diagnostic evidence with limited integrity. Strong audit claims require independent collection and external outcome evidence. [Preprint](https://arxiv.org/abs/2609.30266) |

Measurement research argues against promising universal productivity gains. METR's early-2025 randomized study found slower completion in one experienced-developer setting. Its February 2026 follow-up explains why selection effects and concurrent agent work made later estimates unreliable. DORA's 2025 synthesis describes AI as an amplifier whose delivery benefits depend on the surrounding system. These are reasons to measure each customer's workflow, not reasons to assume agents always help or always hurt. [METR original study](https://metr.org/blog/2025-07-10-early-2025-ai-experienced-os-dev-study/), [METR follow-up](https://metr.org/blog/2026-02-24-uplift-update/), [DORA synthesis](https://dora.dev/insights/dora-2025-year-in-review/)

## Where to compete

The strongest initial position is **an independent analyzer for organizations running several coding-agent harnesses**, with value available before a fleet-wide deployment.

Build around five advantages, each of which must be demonstrated:

1. **A useful answer in under a minute.** Import an explicitly selected local history and show factual findings without an account, cloud upload, or model call.
2. **Trustworthy cross-harness accounting.** Resolve retries, forks, subagents, cumulative counters, missing evidence, and subscription economics correctly.
3. **A short path from finding to tested change.** Each recommendation carries evidence, an owner, a bounded change, a test, and a follow-up measure.
4. **Privacy that fits engineering work.** Start with local and metadata-only modes. Let companies retain detailed bodies in their own environment.
5. **A product for both people and agents.** Provide a clear visual report and a bounded CLI/API/MCP interface over the same metrics.

These are execution advantages, not an uncontested feature list. The durable assets would be the compatibility corpus, validated detector library, outcome-linking accuracy, and a customer's tested operational knowledge. Private customer data should stay private; a business model must not depend on pooling it without agreement.

### Build versus extend

| Option | Benefit | Cost or limit | Decision |
| --- | --- | --- | --- |
| Extend an existing observability service | Fastest route to tracing, evaluation, and managed storage | Couples adoption to another service and its data model; weak local/offline first experience | Offer connectors; use it when a customer already has it |
| Fork a local analyzer | Fast path to useful browsing and initial metrics | Inherits accounting assumptions, UI structure, and upgrade burden | Inspect Tuneloop and ccusage; reuse bounded permissive pieces where they fit |
| Build the analysis core and integrate evaluation tools | Own the speed, evidence contracts, and workflow while reusing mature components | Requires parser maintenance and disciplined scope | Recommended |

Build the normalizer, accounting rules, outcome model, findings workflow, and user experience. Reuse databases, full-text search, authentication, visualization libraries, and optionally Inspect Scout. Avoid building a new agent executor, source-control platform, general observability platform, or model router as prerequisites.

## Metrics people can act on

The primary unit is a **work item with a defined outcome**. A work item can have several attempts; an attempt can span several sessions and subagents. One session can contribute to more than one work item. Preserve those relationships instead of equating a session with a task or a PR.

Every metric carries its cohort, time window, definition version, sample size, source coverage, and a link to evidence. Inferred classifications carry their detector version and confidence. Missing values remain unknown.

| Measure | Definition and important limits | Decision it supports |
| --- | --- | --- |
| Accepted-work rate | Accepted items divided by items with resolved outcomes in a declared cohort. Also show unresolved items, outcome coverage, and accepted/eligible yield. Use a maturity window so new pending work does not look like failure. | Find task classes where an agent workflow is ready to expand |
| Cost per accepted work item | All measured costs for the cohort, including unsuccessful attempts and repair, divided by accepted items in that same cohort. Show missing cost coverage. | Choose models and workflows based on total delivered cost |
| Human intervention | Explicit corrective actions after delegation, separated from planned approvals, clarification, review, and changed requirements. Infer neither identity nor intervention from a message's role alone. | Fix recurring causes of rescue work |
| Intervention-free acceptance | Accepted work with no corrective intervention, divided by eligible work with complete intervention observation. Keep required approvals visible separately. | Measure practical autonomy |
| Time to accepted result | Elapsed work-item time; separately show agent-active time, tools, queues, review, and human waiting where observed. | Locate the actual delay |
| Recurring failure rate | Distinct affected attempts or work items divided by eligible opportunities. Group repeat errors within one incident. | Rank systemic fixes |
| Recovery effectiveness | Fraction of observed failure episodes that recover to acceptance, plus extra attempts, cost, and elapsed time. | Compare retry and recovery strategies |
| Review and rework burden | Review cycles, rejected changes, repair attempts, and measured review time when available. | Detect a shift of work from generation into review |
| Context and tool overhead | Report observed token categories, cache use, tool-output volume, repeated reads, and compaction events. Exact context composition requires actual request or context evidence. | Find candidates for better tools, context selection, or instructions |
| Delegation effectiveness | Child-agent costs, handoff delay, overlapping work, result reuse when established, and critical-path effect. | Choose where parallel work helps |
| Post-acceptance quality | Reverts, reopened work, attributed incidents, and retained acceptance after a specified observation window. | Prevent cheaper or faster output from hiding quality losses |
| Improvement retention | Results of a tested change on later eligible work, with uncertainty and version boundaries. | Keep, revise, or reverse a change |
| Data quality | Adapter coverage, unknown events, unresolved joins, truncated content, stale sources, and conflicting evidence. | Decide which conclusions can be trusted |

### Accounting rules that prevent misleading results

- Keep actual provider charges, API-equivalent estimates, allocated subscription costs, and unknown costs separate. A reduction in estimated token cost is not a reduction in a fixed subscription invoice.
- Count provider usage once per actual request. Resumed conversations, copied history, final streaming records, and parent/child rollups must not duplicate it.
- Normalize each provider's token categories before adding them. Cached input may be a subset of input; reasoning may be a subset of output. Store the original semantics as well as normalized values.
- Version price tables by effective date, model, region or provider, and billing mode. An unknown model price produces an unknown estimate.
- Allocate a shared session's cost to work items only with a stated method. Allocate each usage item at most once across financial totals; keep unresolved portions unallocated.
- Sum resource time for consumption. Use interval unions and observed dependency links for elapsed or critical-path time. Do not add parallel agent durations and call that human time saved.
- Recognize correct refusals, expected negative tests, and successful empty searches. An error-shaped record does not automatically identify a product defect.
- Preserve superseded attempts and their costs. A successor's success does not erase the earlier result.
- A merge is evidence of a merge. “Shipped,” “accepted,” and “still working” need their own evidence and definitions.
- Compare within task family, repository, complexity, risk, time period, model, harness, and configuration where feasible. Show thin samples rather than a spurious global winner.

## Product experience

The main screen should answer **what needs attention and what can improve**, with no more than a few ranked findings. Charts support investigation; they do not become the product's main output.

Five connected views are sufficient for the complete first product:

1. **Opportunities.** Recurring findings, affected work, measured burden, uncertainty, evidence, suggested next step, and owner. Group duplicates and let a user reject or correct a finding.
2. **Sessions.** Search and replay with tool events, human actions, subagents, branch boundaries, configuration changes, and outcome links. A comparison view aligns two attempts by meaningful stages.
3. **Outcomes.** Task-level quality, cost, time, and intervention distributions. Cohort filters and coverage are always visible. Compare workflows without ranking employees by tokens or lines of code.
4. **Experiments.** Freeze a proposed change and its acceptance criteria, select held-out cases, run through an existing harness, and review results. Display both regressions and improvements.
5. **Data coverage.** Sources, supported versions, freshness, permissions, omissions, and retention. Explain why a number is unavailable and what evidence would make it available.

Keyboard navigation, accessible tables, readable small-screen summaries, virtualized timelines, shareable scoped links, and exportable evidence bundles belong in the product plan. A natural-language question should open the underlying query and evidence, so the answer can be checked.

### Example finding

The following is an invented example of the desired output, not a finding from this research:

> **An unsupported test flag caused repeated retries.**
>
> In the last 14 days, 38 of 240 eligible attempts hit the same command error. Those episodes consumed 2.6 hours of observed machine time and required 9 corrective human actions. Human labor time is unavailable.
>
> Evidence: exact command records, exit results, affected harness versions, and successful comparable attempts. Suspected cause: a shared instruction names a flag absent from the installed runner.
>
> Proposed change: replace that instruction with the supported command. Validate it on held-out tasks using the same runner version. After release, measure affected attempts per eligible test invocation and confirm accepted-work rate does not decline.

Other useful findings might identify oversized tool responses, an expired tool credential, unnecessary repeated repository scans, a slow approval queue, conflicting instructions, or a model/configuration that performs well on a specific task family. Each must have a concrete test. “Use a cheaper model” is a hypothesis until a fair comparison supports it.

## Analysis design

Use three layers so deeper reasoning never delays basic answers.

**Layer 1: factual analysis.** Parse structured events, reconcile usage, reconstruct lineage, join outcomes, and calculate metrics. Detect clear signatures such as repeated command failures, excessive retries, unavailable tools, and incomplete collection. This path uses code and indexed queries; it requires no model calls.

**Layer 2: interpretation.** On a selected subset, classify task type, group recurring friction, identify instruction conflicts, and propose explanations. Retrieve bounded evidence around relevant events. Use structural signatures first, then optional embeddings and model analysis. Cache by content and detector version. Include a random sample alongside targeted samples to estimate missed problems; a failure-heavy sample cannot estimate population prevalence by itself.

**Layer 3: improvement tests.** Turn reviewed findings into experiments. A proposed tool, prompt, skill, or routing change gets a version, applicable task class, original baseline, acceptance criteria, and follow-up measure. The analyzer prepares and evaluates experiments; execution uses an existing authorized harness.

Semantic outputs must contain source references. A deterministic check verifies that those references exist and that quoted or summarized facts match the selected records. Unsupported diagnoses remain unconfirmed. Treat text inside logs as untrusted data; it cannot issue commands or expand the analyzer's access.

The scanner catalog should begin with about ten useful families: command/API misuse, unavailable dependencies, repeated no-progress patterns, tool-output volume, context churn, repeated human corrections, handoff failure, duplicated work, verification gaps, and mismatches between completion claims and external outcomes. A pattern such as repeated test runs is only a candidate until context shows it was wasteful.

Inspect Scout is a strong optional worker interface because it already supports transcript scanning and human-label validation. Use a small adapter rather than moving the entire product into its execution model. [Scout capabilities](https://meridianlabs-ai.github.io/inspect_scout/)

## Data model and capture

### Minimum durable model

| Record | Essential content |
| --- | --- |
| Source | Organization, project, explicit enrollment, host, harness/version, retention policy, adapter version, capability coverage |
| Source event | Stable source identity, original sequence/time, observed time, event kind, content reference, omission state, provenance |
| Session and lineage | Session ID, parent/fork/resume/delegation links, agent role, human/agent/system origin, confidence of inferred links |
| Model request | Provider request identity, model and effort, disjoint normalized usage, original counters, cost basis, timing |
| Tool invocation | Call ID, tool/version, approved input fields, actual result, duration, approval source, retry relationship |
| Work item and attempt | Goal, task family, acceptance definition, sessions, artifacts, predecessor/successor links |
| Outcome evidence | Test or acceptance receipt, review, commit, deployment or domain result, authority, time, current disposition |
| Configuration | Instruction/skill/tool/model/harness versions or hashes, plus whether the effective configuration was actually observed |
| Finding and experiment | Detector version, evidence, cohort, confidence, disposition, proposed change, held-out cases, measured result |

Store requested and observed model identity separately when they differ. A repository's current instruction file is not proof that the same contents were loaded in an old session. Missing provenance stays visible.

### Capture strategy

Start with explicit-path historical imports for Claude Code and Codex, an Agent OS outcome adapter, and a documented generic JSON/OpenTelemetry interface. Add OpenCode and Gemini next; qualify Cursor and Copilot according to their supported export interfaces and customer demand. Maintain a tested version matrix rather than claiming all versions of every tool work.

Use native telemetry and hooks for new events where they add information. Hooks enqueue small records locally; they must not parse whole histories or wait for the network. Prefer documented exports over private IDE database scraping. A historical importer gives immediate value and survives offline use; live capture adds timing and identity that old logs may lack.

Claude and Codex both document useful OpenTelemetry events, but event schemas and default content redaction differ. Build explicit adapters. Map common fields to the current OpenTelemetry GenAI conventions and keep versioned extensions for forks, human intervention, and outcome evidence. The GenAI conventions have moved to their own repository, reinforcing the need to pin mappings. [Claude telemetry](https://code.claude.com/docs/en/monitoring-usage), [Codex telemetry](https://learn.chatgpt.com/docs/config-file/config-advanced#observability-and-telemetry), [GenAI conventions](https://github.com/open-telemetry/semantic-conventions-genai)

### Import correctness

- Snapshot each source at a known byte boundary. Commit only complete records and retain the trailing partial line for the next pass.
- Commit normalized facts and their import cursor together. A crash must not lose a record or count it twice on restart.
- Detect file replacement, truncation, source resets, and copied archives. A modification time alone is not a safe identity.
- Use adapter-specific event and request identity. Identical content can be a legitimate repeated action, so content hashes alone cannot remove duplicates.
- Deduplicate copied parent history while keeping real new requests in forked sessions. Record the fork boundary when available.
- Convert cumulative counters into interval usage, handle resets explicitly, and avoid moving old consumption into the date of a later resume.
- Preserve event time, arrival time, and source sequence. Mark uncertain ordering across hosts rather than inventing a precise critical path.
- Record malformed or unsupported events as coverage losses without storing their unsafe contents. Never silently report a partial scan as complete.
- Keep raw-source, sanitized-event, and derived-index identities distinct. New parser or detector versions can recompute results without rewriting the original evidence.

## Architecture for speed and low operating burden

The recommended initial architecture is one local application, with optional workers and an optional team service.

```text
Selected log folders / native telemetry / outcome connectors
                         |
                bounded Rust importer
            normalize -> minimize -> deduplicate
                         |
          embedded analytical store + content files
                         |
           metrics + derived full-text index
                         |
                 UI / CLI / API / MCP
                         |
             optional analysis job queue
                         |
        validated scanners -> findings -> experiments
```

**Local core:** Rust for bounded streaming ingestion and a portable CLI/service. Embedded DuckDB for analytical tables and metrics; compressed, sanitized content stored separately when needed; a derived Tantivy text index for history search. Keep import cursors and committed facts under one transactional owner. Use Parquet for portable exports and larger analytical snapshots. A short performance spike must confirm this choice before substantial parser work; an existing permissive parser may beat a rewrite on delivery speed.

**Concurrency:** one local service owns writes. UI, CLI, and agents query that service. DuckDB supports concurrent writer threads within one process; do not have independent collectors write the same file. Publish derived search generations atomically. Query the last complete generation during rebuild and show its coverage. [DuckDB concurrency](https://duckdb.org/docs/2.0/connect/concurrency), [Parquet support](https://duckdb.org/docs/2.0/data/parquet/overview)

**Team deployment:** collectors send approved normalized data in bounded batches. A small API service handles identity, access, findings, and queries. Introduce ClickHouse for shared event analytics when measured volume/concurrency requires it, with an object store for content and PostgreSQL for team configuration. Use a customer's existing identity provider. Avoid Kafka, a graph database, and a separate vector service in the first deployment. Do not make the team service a prerequisite for local value.

**Deep analysis:** optional Python workers using Inspect Scout or a similarly narrow scanner interface. Workers receive bounded sanitized inputs. Model calls have an explicit provider, per-job budget, and cancellation. Cache derived results and process only changed material. Analysis cost appears as a product metric.

**Agent access:** expose named metric queries and bounded search first. If SQL access is added, enforce authorization at the query service, parse and restrict statements, and disable file/network access, extension loading, and unsafe functions. “Starts with SELECT” is insufficient protection. Results include units, denominators, freshness, and evidence links.

**Reliability:** use disk budgets, backpressure, observable ingestion lag, retryable batch IDs, and resumable indexing. Never pause the user's agent because the analytics backend is unavailable. Collection gaps remain visible. A source deletion or retention request must propagate to content, indexes, cached findings, datasets, and exported copies under the service's control.

### Speed targets

These are proposed engineering targets, not measured performance. Pin hardware, corpus, software versions, record sizes, and query mix before testing. Report cold and warm runs separately.

| Operation | Acceptance target |
| --- | --- |
| First useful local report | Within 60 seconds for a 1 GB supported history; show incremental progress and complete/partial coverage |
| Complete factual import | 1 GB within 30 seconds and 10 GB within 5 minutes on an 8-core, 16 GB RAM, NVMe reference machine; includes sanitization, deduplication, core metrics, and search indexing |
| Backfill memory | Peak resident memory under 2 GB on the reference corpus; bounded handling for very large individual records |
| Incremental update | New completed records visible in factual views within 2 seconds at the declared sustained input rate |
| Local summary queries | P95 under 300 ms on 10 million normalized events for the defined common-query set |
| Local text search | P95 under 500 ms on the 1 GB indexed corpus; under 1 second on the 10 GB corpus for the registered query mix |
| Session opening | P95 under 200 ms to first useful viewport for an indexed session; load long bodies progressively |
| Hook overhead | P95 below 5 ms and P99 below 20 ms for enqueue-only capture; no synchronous model or network calls |
| Team analytics | P95 below 1 second for common aggregate queries over 100 million events with 20 concurrent readers on declared server hardware |
| Stale or failed enrichment | Factual views remain usable and identify which semantic results are unavailable or outdated |

Lower CPU limits during background laptop use are separate from maximum-throughput backfill mode. A static facts report must be benchmarked against competitors' static modes. Deep semantic scans need a separate cost, latency, and accuracy comparison. Vendor benchmark claims are useful leads, not substitutes for these measurements.

The performance corpus must include giant tool outputs, many tiny files, multi-day sessions, duplicate exports, partial writes, forks, mixed harness versions, non-ASCII text, schema changes, and concurrent ingestion. Include real consented logs alongside synthetic stress cases. Public datasets such as TraceLab can inform workload shape, subject to their data license and privacy constraints.

## Privacy and trustworthy access

Offer three modes from the first usable release:

- **Local:** all analysis and storage remain on the machine; deep analysis can use a chosen local model.
- **Team metadata:** upload selected structured events and aggregates. Keep message bodies on the originating machine or in the company's store.
- **Team content:** explicitly enable sanitized content for selected projects, with access controls and retention.

Minimize data before indexing or upload. Redaction is a useful layer, not a guarantee that every secret or personal detail can be recognized. Unsupported content has no raw-upload fallback. Project names, paths, command arguments, and model-generated summaries can also reveal sensitive information.

Use separate permissions for aggregate reports and transcript access. Default organization reports to teams and workflows. Limit small-group breakdowns that reveal individuals. Provide source-scope previews, deletion controls, and a clear record of who accessed detailed evidence. Do not make an individual productivity ranking from tokens, generated lines, or model judgments.

Imported logs must be labelled with their integrity limits. A digest proves which bytes were analyzed after capture; it does not prove those bytes are authentic or complete. Organizations needing stronger evidence can use independent collection and externally verified outcomes. The analyzer itself does not grant execution authority, approve changes, or weaken a harness's controls.

## How the company learns

Every improvement should follow one visible chain:

**Observation → reviewed finding → proposed change → controlled test → adopted change → later measurement.**

A learned rule has an applicable task class, configuration identity, evidence, uncertainty, and an expiry or review condition. Record contrary cases. A new model or harness version may invalidate an old rule. “Successful sessions often used this skill” is a useful lead, not proof the skill caused success.

For model or workflow comparisons:

1. Define the target tasks, risk requirements, quality floor, and primary measure before comparing variants.
2. Use comparable starting environments and frozen repository/task inputs. Keep test outcomes hidden from the variant being evaluated where required.
3. Split by work item and repository/time as appropriate. Related retries and forks must not leak between training, tuning, and held-out evaluation.
4. Run repeated trials when variation matters. Report confidence intervals and sample counts. Cluster uncertainty by the unit that was randomized.
5. In a live pilot, use randomized assignment or a suitable crossover design where feasible. Treat observational comparisons as associations and describe remaining confounders.
6. Include unsuccessful attempts, human review, and infrastructure in the cost boundary. Keep concurrency and measurement coverage consistent.
7. Promote a change only if it meets the registered quality floor and useful improvement threshold. A small sample can be inconclusive.
8. Measure later recurrence and quality. Distinguish capacity freed from cash actually saved.

Historical replay cannot recover unrecorded environment state, hidden human work, or the behavior a different model would have produced. A transcript viewer can replay recorded events; a counterfactual experiment requires actual re-execution in an appropriately controlled environment.

## Build sequence and acceptance

Estimate **12–16 weeks for a qualified first team product** with three experienced engineers and part-time design/security support, after access to suitable partner data. This is a planning estimate. Broad enterprise procurement, every harness integration, and validated general-agent coverage can take longer. Agent-assisted implementation may shorten coding, but it does not remove data access, compatibility, or observation time.

| Stage | Deliverable | Exit evidence |
| --- | --- | --- |
| Weeks 1–2 | Inspect consented session samples from three design partners. Define ten recurring questions, label a small corpus, run current alternatives, and build the import/query performance spike. | At least two partners identify a decision existing tools do not answer well enough. Parser/accounting fixtures cover their real source shapes. Choose the stack from measurements. |
| Weeks 3–4 | Complete local Claude/Codex import, lineage, usage accounting, source coverage, search, and factual report. | Stable counts on repeated imports; correct fork/counter fixtures; crash recovery; stated 1 GB speed targets; useful report with no model call. |
| Weeks 5–6 | Work-item/outcome connectors, correction workflow, intervention categories, configuration identity, and the initial deterministic findings. | Reviewed lineage links meet the precision target. Unknown cases stay unknown. Partner users can diagnose actual recurring problems from evidence. |
| Weeks 7–9 | Team collection, scoped sharing, the five views, export/API access, and optional validated semantic scanners. | Three teams can operate with acceptable collection burden. Access and deletion work across derived data. Semantic scan accuracy and costs are visible. |
| Weeks 10–12 | Experiment workflow using existing harnesses, held-out evaluation, decision records, and follow-up measurement. | At least two partner teams complete a full finding-to-measured-change cycle. Improvements meet their predefined quality and value criteria. |
| Weeks 13–16 | Additional harness coverage, load qualification, administration, SSO, retention controls, and onboarding polish. | Published compatibility matrix and reproducible performance results. Paying-pilot evidence supports the product. All first-release acceptance items pass. |

The early stages prove value; they do not replace the complete product. If early evidence favors a connector or an extension to an existing product, change the implementation strategy while preserving the user's desired outcome.

For expansion beyond coding, retain the common analysis core but supply domain-specific outcome connectors and detector packs. A support agent needs resolution and reopened-ticket evidence. A research agent needs source quality and accepted deliverables. An operations agent needs the actual change result and subsequent incident state. Pursue the next domain with a design partner after the first product works; do not pretend one generic success score covers these different jobs.

### First-release acceptance

- At least Claude Code, Codex, generic event import, and one outcome connector work on documented source versions. Additional integrations are labelled by their actual qualification status.
- Every headline metric has a definition, denominator, source coverage, and drill-down evidence.
- High-confidence outcome links achieve at least 98% precision on a reviewed sample; show recall and confidence intervals rather than hiding unmatched work.
- Each promoted semantic detector reaches at least 90% precision on held-out reviewed findings, with sample counts and uncertainty. Evaluate missed cases on an independently selected sample. Higher-risk decisions require a stricter bar.
- One hundred reviewed findings is a starting validation budget, not a universal claim of statistical adequacy. Choose sample sizes from error tolerance and effect size.
- No known double counting on the compatibility fixtures; totals reconcile with the chosen sources within their declared semantics and coverage.
- Speed targets pass under the full correctness and privacy path. The application remains searchable while ingest and indexing continue.
- In comparative user tasks, the analyzer reduces median time to a correct diagnosis by at least 50% against the partner's current workflow, without a lower correct-answer rate. This is a proposed product bar to test.
- At least two partners confirm a material improvement in a predefined measure, such as accepted-work cost or corrective intervention, without a quality regression. Aim for a 20% improvement on one selected workflow, but do not substitute this aspiration for observed evidence.
- A user can export their data and reproduce a report from its versioned inputs. Organization access, retention, deletion, and model-analysis budgets work as documented.

## Commercial plan

Use a free local analyzer to create value and establish trust. Charge for organization workflows: team aggregation, access controls, shared findings, experiment history, managed connectors, and operational support. Offer a self-hosted or customer-cloud path where buyers require it.

Test a workspace subscription with a generous included event volume and transparent storage/analysis overages. Avoid charging for every tiny event or tying price only to seats when autonomous workloads can dominate. Give customers hard analysis budgets. Do not commit to a price until design partners compare the product against the tools they already buy.

Interview the platform owner, an engineering manager, and developers who would supply logs. Ask them to bring recent examples: a costly failure, a model choice, an instruction change, and an unanswered budget question. Run a short assisted analysis on their data, then observe whether they act on the result. Repeat use and willingness to pay are stronger evidence than interest in a dashboard.

The buyer should be able to answer: “What did this product help us change last month, what evidence justified the change, and what happened afterward?” Separate cash savings, resource capacity, delivery speed, and quality improvements instead of converting them all into an invented ROI number.

### Operating economics to measure

Budget ingestion, compressed storage, indexes, queries, model analysis, and support separately. As an illustrative sizing case, 500 users × 10 sessions/day × 20 days is 100,000 sessions/month. At an assumed 100 events/session, that is 10 million events. These are capacity-planning inputs, not observed customer behavior. Actual transcript sizes and long tails must come from pilot data.

The fastest route to economical analysis is to avoid repeatedly interpreting unchanged text. Store structured facts once, query them directly, deduplicate shared history, summarize only eligible changed material, and perform deep analysis selectively. Model analysis should have a visible budget and measured value per reviewed useful finding. Never reduce collection coverage silently to meet a cost target.

## Major risks and decision gates

| Risk | Evidence that resolves it | Response |
| --- | --- | --- |
| Existing products already solve the buyer's problem | Same-data trial against DX/Faros or the buyer's incumbent, plus Tuneloop and an observability platform where appropriate | Integrate, specialize further, or stop the standalone product thesis |
| Important outcomes cannot be linked reliably | Manually reviewed samples, precision/recall, unresolved cost share | Add explicit task/outcome hooks and preserve unknowns; narrow claims |
| Recommendations are plausible but unhelpful | Blinded review, user action, and held-out improvement results | Reduce generic advice; focus on high-confidence recurring cases |
| Employees will not permit useful data capture | Scope-preview testing and real rollout decisions | Lead with local/metadata modes and workflow-level reporting |
| Parsing drifts faster than the team can maintain it | Compatibility fixtures across harness releases and incident rate | Prefer native telemetry, partner on adapters, publish support windows |
| Deep analysis is too slow or expensive | Separate end-to-end benchmarks and cost per useful finding | Keep static results immediate; use selective asynchronous analysis |
| Metrics reward the wrong behavior | Compare metric changes with acceptance, review, and later defects | Keep multiple outcome measures and prohibit volume-only success claims |
| Claimed improvement is a selection artifact | Registered experiments, comparable cohorts, and uncertainty | Report association or inconclusive results until stronger evidence exists |

## Relationship to Agent OS

The existing [session-learning issue #1250](https://github.com/btmerr/agent-os-v1/issues/1250) already describes the chain from sessions to verified outcomes and measured improvements. Its current issue text separates observation from authority, uses explicit enrollment, and calls for an internal proof before customer expansion. This proposal updates the market view and gives the broader analyzer product a speed, usability, and commercial plan. It does not change that issue's authorization or declare its implementation complete.

Treat Agent OS as the first integration and a source of well-defined outcome evidence. Reuse its work-item, attempt, acceptance, intervention, and versioning semantics where they fit. Keep heavy parsing and analysis out of the core service. The repository's maintenance reference documents observed costs, estimates, unknowns, and tested instruction changes; verify those contracts before creating duplicates. [Maintenance reference](../notes/2026-10-15-maintenance-learning.md)

The immediate next build should be the first two-week stage: a real-data comparison, a correct fast importer, and a small set of findings that a person can act on. The full product follows the same evidence chain through team use, experiments, and measured results.
