---
title: Agent OS repository audit and reliable agent development proposal
source: repo; primary sources linked in the research table
fetched: 2026-11-07
reverify: 30
topics: repository audit, agent context, architecture, documentation, concurrent development, evaluation
kind: research
corpus_status: current
applies: planning, execution, verification, review
paths: AGENTS.md, CLAUDE.md, agentos/architecture_contract.py, agentos/architecture_modules.json, agentos/corpus.py, agentos/context_assembly.py, agentos/rule_registry.py, tools/operator.py
---

# Agent OS repository audit and reliable agent development proposal

Status: Brian authorized incremental execution on November 7, 2026, then
directed continuous completion on November 8. Report progress and continue
the accepted work, coordinating with Claude. The [execution checklist](../plans/2026-11-07-agent-codebase-audit-checklist.md)
records the whole scope, evidence, ownership, and current checkpoint. The file-purpose audit and optional integration are complete at the closure
revision; exhaustive semantic certification and enforced rollout are not claimed. Existing authorization boundaries
and the graph's role as the work authority remain in force.

## Recommendation

Run an exhaustive repository audit, and use it to build a maintenance system
that lets a new agent work correctly from a small amount of current evidence.
Every file must be accounted for. Review files in the context of the behavior
they implement. Keep that knowledge current through the normal change process.

Success means a fresh agent can find the right implementation and its callers,
understand the intended behavior, select valid proof, make a bounded change,
coordinate with other writers, and report the result accurately. It should be
able to do this without private memory or the transcript of earlier work.

The program has two deliverables: repair today's accumulated confusion, and
prevent the same confusion from returning. Documentation, retrieval, tests,
module boundaries, operational tools, and coordination all contribute. More
documentation alone cannot meet this objective.

Use the repository's existing architecture manifest, corpus, rule registry,
requirements, proof selection, and landing tools. Extend these where evidence
shows gaps. Keep the graph as the authority for work and completion. A catalog
describes the system; an index helps find evidence; neither grants authority.

### Brian's concrete failure cases

Brian clarified the priorities on November 7:

1. Planning failures are common.
2. Failures discovered near the end of long-running work cause expensive rework.
3. Graphmart was built, then allowed to break through lack of maintenance.

These are the program's initial acceptance cases. The audit must improve the
planning and delivery process, preserve useful work, and maintain features
through subsequent changes. Repeatedly rediscovering, repairing, or rebuilding
the same capability is a failure even when each individual repair passes tests.

Brian further required an independently reviewed proposal and a documented
purpose for every single file. Those purpose records must help determine what
must be changed, checked, and updated whenever the repository changes. This is
an explicit program deliverable, not optional documentation polish.

Brian also required tests before broad rollout and warned that additional
safety frameworks can create more failures than they prevent. Preserving the
recent reliability gains is an explicit acceptance condition. New analysis and
checks begin in observation mode, and every proposed refusal must earn its place
through reduced failures and rework without rejecting currently valid work.

## Scope and evidence boundary

The initial census covers every tracked path at commit
`ed9ceea6e1a052ebcf2a27b007024dbd78aefcc2`. The companion
[census](2026-11-07-repo-comprehension-census.json) records each path, Git blob,
mode, type, and byte count, plus reproducible measurement methods.

The proposed audit includes Python, web and Swift code; tests and fixtures;
schemas and migrations; containers and deployment configuration; scripts and
hooks; documentation, plans, research, screenshots, fonts, and other assets.
Generated and vendored material gets an explicit review method, not an exemption.

Inspect outstanding branches, open PRs, and relevant untracked work separately
to identify competing implementations and unmerged decisions. They must not be
mistaken for main. External repositories are included at the interfaces Agent OS
depends on; a complete audit of their internals would be a separate scope.
Ignored caches, credentials, logs, and production data are not source files.
Record their roles and lifecycle without ingesting their private contents.

This proposal uses static repository evidence and selected implementation reads.
It does not claim to have audited the behavior of every file or verified live
capabilities. Historical operator notes were used to locate ongoing work, then
checked against the available checkout and files.

## What the current repository shows

| Observation at the baseline | Implication |
| --- | --- |
| 2,631 tracked files: 691 under `agentos`, 535 under `tests`, 259 under `tools`, 640 under `corpus`, 422 under `docs`, and 55 under `apps` | A Python-only inventory misses much of the system. Directory counts include assets and fixtures. |
| 1,386 Python files, 505 Markdown files, 37 Swift files, and 32 JavaScript files | The audit needs different evidence methods by file type and execution surface. |
| The architecture manifest covers 638 package modules; 155 have unknown ownership and dependency direction; 154 have unknown purpose and several other fields | Coverage of paths already exists, but a declared row does not guarantee useful knowledge. |
| Every manifest row has a nonempty focused-test list | Test names are a useful starting point. They do not establish that assertions cover the intended behavior. |
| `agentos/service.py` has 14,690 lines; `brain.py` 4,998; `oracle/planner.py` 4,776; `server.py` 4,735 | Some changes require navigating large files and shared responsibilities. These are candidates for dependency and change-history analysis, not automatic split targets. |
| `docs/OPERATIONS.md` has 3,575 lines and `docs/AGENT_API.md` 3,255 | Task-specific retrieval and generated reference sections could reduce repeated reading. Splitting must preserve stable links and semantics. |
| `rule_registry.py` declares 36 enforced, seven partial, and two memory-only rules | Existing enforcement is valuable. The audit must distinguish declared enforcement from behavior demonstrated by rejection and valid-use tests. |
| `architecture_contract.py` checks repository bindings and manifest paths, but its dependency classification is explicitly advisory and narrow | Reuse binding checks. Do not describe the whole architecture as mechanically enforced. |
| `corpus.py` already provides a digest-bound FTS5 index, typed document status, bounded packets, and freshness checks | Build on this retrieval surface. First measure what it cannot answer. |
| `AGENTS.md` and `CLAUDE.md` are identical at this commit | There is no observed instruction divergence here. Preserve one canonical meaning across model-specific entry files. |
| Five groups of files larger than 100 bytes are byte-identical | These include instruction mirrors, font licenses, and proof images. Exact duplication is not evidence that any should be deleted. Behavioral duplication still needs analysis. |

There is also a revision problem. This conversation initially opened a clean,
detached October 5 checkout at `8dd31c83`; current main at inspection was the
November 7 baseline above. The local worktree registry listed 314 entries,
including old and prunable entries. That is an inventory observation, not 314
active agents. Agents need an explicit view of checkout, main, and deployed
revisions before drawing conclusions.

The existing `tools/operator.py audit` already reads from `origin/main` and
`inspect` already describes a bounded runtime diagnosis. Reuse them where their
scope fits. Investigate adoption and missing coverage before adding another
command that answers the same question.

### Relationship to today's knowledge program

At the initial census, an untracked plan, `corpus/plans/2026-11-07-repo-knowledge-system.md`, was found
in the existing `claude/repo-knowledge` worktree. It proposes a capability
registry, generated status, runbooks, operational commands, rules, and restored
Pulse reports. It was absent from the fetched main at this inspection. Its
reported Brain pause is not independently reverified by this research.

While the independent review ran, that program landed at `b9a80b99`. Main now
includes `agentos/feature_registry.py`, generated `docs/FEATURES.md`,
`tools/feature_status.py`, ten runbooks, and operator commands. The feature
registry distinguishes code location and a passing smoke check from requirement
acceptance. Runbook edits also select `test_runbooks` through the existing
release-impact path. These are verified source observations, not a fresh claim
that every feature or runbook works in the deployed system.

Keep those deliverables and integrate this proposal into that program after
discussion. Extend the actual feature registry and impact path with exhaustive
artifact coverage, semantic review, safe retirement, concurrency rules, and
measured agent performance. Do not create a competing registry or backlog.

The initial R4 calculation treated file presence as merged implementation.
The landed wording now makes the narrower evidence claim requested in this
proposal. Continue to require acceptance evidence across relevant configuration,
database state, worker images, clients, and modules. Age and missing evidence
must remain visible, and ongoing maintenance still needs the lifecycle checks
defined below.

## Research findings

Sources were inspected on November 7, 2026. Empirical studies, engineering
reports, and tool documentation support different kinds of claims. None proves
that its architecture will work unchanged in Agent OS. The application column
contains recommendations for this repository.

| Primary source | Evidence and limit | Application to Agent OS |
| --- | --- | --- |
| [OpenAI, Harness engineering, February 2026](https://openai.com/index/harness-engineering/) | An engineering account of repository-resident knowledge, short entry instructions, observable environments, automated architecture checks, and continuing documentation maintenance. This is a case study, not a controlled comparison. | Make knowledge discoverable and checkable. Treat the entry file as a route to evidence. Retain Agent OS's stronger existing landing and authorization requirements. |
| [Anthropic, Effective context engineering, September 2025](https://www.anthropic.com/research/effective-context-engineering-for-ai-agents) | Describes context limits, selective retrieval, compact tool results, and externalized task state. It is design guidance rather than a quantified result on this codebase. | Give agents bounded, relevant source excerpts and explicit retrieval paths. Preserve essential requirements through compaction. |
| [Evaluating AGENTS.md, September 2026 revision](https://arxiv.org/html/2602.11988v3) | Four agent/model configurations on SWE-bench Lite and CTXbench. Context files did not produce a significant general success improvement and increased cost. The study concerns Python issue resolution, not every operational or safety task. | Do not assume generated overviews help. Evaluate each instruction and keep necessary constraints even when they do not improve patch benchmarks. |
| [Probe-and-Refine Tuning, June 2026](https://arxiv.org/html/2606.20512v2) | Iteratively tested guidance improved mean resolution from 25.5% unguided and 28.3% static to 33.0% in a constrained model setup. Benefits chiefly concerned reaching useful files. The authors identify model specificity, a length confound, and benchmark concentration. | Improve guidance from observed mistakes and held-out tasks. Test each model family; do not assume prompt transfer. |
| [Agent Retrieval Bench, July 2026](https://arxiv.org/html/2607.24882v1) | Evaluates 427 samples across 25 repositories, including tests, failure traces, change impact, and cases with no useful local answer. No retrieval family wins throughout. File retrieval does not prove useful-span retrieval or correct repair. | Compare lexical, structural, and semantic methods on Agent OS tasks. Measure missing dependencies and useful spans, not just plausible search hits. |
| [How Should Agents See Code, November 5, 2026](https://arxiv.org/html/2611.07286v1) | A new preprint compares syntax, call, dependency, documentation, and hybrid views. Improvements vary by task; lower token use does not consistently improve patch success. The main study uses one agent stack, and workflow hooks confound some representation effects. | Start with precise source-backed views. Keep the raw-source route available. Treat a hybrid graph as an experiment, not a universal winner. |
| [Instruction-file adoption and maintenance, November 2, 2026](https://arxiv.org/abs/2611.02383) | A new descriptive study of 3,387 files across 1,000 repositories reports divergent guidance in 16.1% of 386 examined section pairs. Structural template coverage is not coding success. | Generate or validate model-specific mirrors from a common contract. Do not inflate instructions to satisfy a template. |
| [Cognition, Multi-Agents: What's Actually Working, April 2026](https://cognition.com/blog/multi-agents-working) | Reports practical benefits from additional reasoning agents with writes kept single-threaded. It is vendor experience, not proof that all parallel writers fail. | Use parallel inspection where helpful and one writer for a shared contract or tightly coupled change. Share decisions explicitly. |
| [Anthropic, parallel compiler agents, February 2026](https://www.anthropic.com/research/building-c-compiler) | The team reports that strong verifiers and separable tasks enabled progress. Agents duplicated work when all encountered one shared bottleneck. | Partition by independent behavior and dependencies. Test integration between partitions. More agents do not repair a poor task decomposition. |
| [Cursor, Scaling long-running autonomous coding, January 2026](https://cursor.com/blog/scaling-agents) | Reports coordination failures with shared-file locking and gains from distinct planning and execution roles. Experiments still required review. | Reuse the graph and landing queue. Avoid a second hand-maintained coordination file or indefinite file locks. |
| [Aider repository maps](https://aider.chat/docs/repomap.html) | Documents compact symbol maps and dependency-based relevance ranking. This explains a usable mechanism, not universal superiority. | Offer on-demand symbol and caller views with a context budget and exact source locations. |
| [Backstage catalog descriptors](https://backstage.io/docs/features/software-catalog/descriptor-format/) | Separates components, APIs, resources, systems, ownership, and relations in structured metadata. Catalog entries alone do not prove delivery. | Borrow the schema concepts and extend existing metadata; do not install a portal merely to obtain a catalog. |
| [Diataxis](https://diataxis.fr/) and [Google's documentation chapter](https://abseil.io/resources/swe-book/html/ch10.html) | Explain different documentation needs and maintaining documentation within engineering workflows. These are established practices, not agent-specific trials. | Separate reference, explanation, task recipes, and onboarding. Review documentation alongside the code it describes. |
| [ARCHITECTURE.md](https://matklad.github.io/2021/02/06/ARCHITECTURE.md.html) | Describes a short architectural map, major boundaries, and invariants for unfamiliar contributors. | Write a stable system explanation; generate volatile file and symbol details. |
| [Import Linter layer contracts](https://import-linter.readthedocs.io/en/latest/contract_types/layers/) | Provides executable dependency-direction and exhaustive-layer checks. Static imports cannot express every runtime dependency. | Add narrow, approved architecture constraints through existing gates, with explicit treatment of dynamic edges. |
| [Vulture's documented limitations](https://github.com/jendrikseipp/vulture) | Python's dynamic behavior can produce both missed dead code and false unused-code reports. | Use static findings as candidates. Check dispatch, plugins, schemas, old data, and external callers before retirement. |
| [Branch by Abstraction](https://martinfowler.com/bliki/BranchByAbstraction.html) | Describes replacing internals behind a boundary while continuing to release. It does not establish that a particular abstraction is necessary. | Refactor verified behavior in small steps, with compatibility and rollback where needed. Remove transitional code after migration. |

The apparent disagreement about instruction files is useful. Generic guidance
can add cost, while targeted and tested guidance can help some models. The
decision criterion should be performance on our own work, not the amount of
knowledge written down. Likewise, successful parallel-agent demonstrations
depend on task separation and strong verification; they are not evidence that
uncoordinated edits to shared state are safe.

## The knowledge model

Preserve separate answers to four questions:

| Question | Authority | Useful derived view |
| --- | --- | --- |
| What should the system do? | Accepted requirements, invariants, approved decisions, current user direction | Capability contracts and requirement coverage |
| What does this revision implement? | Source, schemas, configuration definitions, and behavioral tests at a named revision | Module map, symbol index, dependency and change-impact views |
| What is operating now? | Deployment identities, configuration observations, migrations, runtime probes, and receipts | Timestamped live status with explicit unknown or stale evidence |
| What work is underway or finished? | The existing graph and its requirement evidence | Generated progress and audit coverage reports |

Code and tests can both be wrong. When they disagree with an accepted outcome,
record a defect. Do not rewrite the outcome to match the implementation. When
the intended outcome is unknown, retain the uncertainty and seek a decision
only if the next action depends on it. An old plan, retrieved note, or apparent
majority of agent opinions must not silently become authority.

### Stable explanations and generated facts

Keep a short entry contract for universal requirements and navigation. Place
subsystem-specific constraints near their implementation or in a bounded
subsystem contract. Generate model-specific mirrors only where a client needs
them. Validate their meaning and precedence across supported clients.

Each subsystem needs a concise explanation of its purpose, inputs and outputs,
state transitions, side effects, boundaries, failure recovery, and test entry
points. Document why non-obvious constraints exist. Public and effectful
interfaces need clear contracts; ordinary private helpers should not acquire
prose that merely repeats their code.

Generate inventories, signatures, route tables, schema references, test
mappings, and catalog pages from their existing definitions where possible.
Mark generated output and document its producer. Every file maps to a
subsystem contract or a justified artifact class and has its own documented
purpose. A directory label or subsystem summary alone does not satisfy file
coverage. Keep each statement concise and link to shared contracts for detail.

### A purpose record for every file

Establish the complete purpose catalog during this audit and maintain it through
every subsequent change. The goal is to avoid rediscovering file roles in each
session. Purposes remain editable when responsibilities change; the catalog
must not freeze an obsolete design.

Every tracked path must resolve to exactly one current record, including tests,
fixtures, configuration, scripts, documents, binary assets, generated outputs,
vendored material, and the catalog's own files. Removed paths retain history.
Unknown purpose is acceptable during investigation but does not count as a
completed file review. If no justified purpose can be established, the result
is an explicit investigation or retirement candidate, not invented prose.

A confirmed rename preserves record identity; a copy gets a new identity.
Deletion retires the old path while retaining its obligations until they are
resolved. A later file reusing that path must explicitly establish its role.
Git rename detection is evidence, not a sufficient identity decision. Record
symlink targets without following them outside the repository. A submodule
record names its purpose and pinned external source; it does not claim the
external contents were audited.

| Field | Meaning and maintenance |
| --- | --- |
| Identity and path | Repository, current path, artifact type, and stable record identity with rename history. Git observations provide content identity. |
| Purpose | A specific statement of why this file exists and the responsibility it carries. State multiple responsibilities when they genuinely exist; flag accidental mixtures for review. |
| Supporting outcome | Capability, accepted requirement, contract, or historical/provenance role that justifies keeping it. |
| Ownership | Maintainer role and subsystem; active writer assignment is obtained from the task graph. |
| Lifecycle | Active, generated, vendored, historical, superseded, or retired; generator/upstream, replacement, licensing, and retention obligations where relevant. |
| Relationships | Typed links to callers, consumers, schemas, produced artifacts, tests, documentation, runtime jobs, and deployment resources, with evidence and confidence. |
| Change obligations | Applicable existing rules and explicit triggers for compatibility work, documentation, generation, proof, runtime validation, or retirement review. |
| Validation | Reviewed source binding, evidence references, unresolved questions, and review provenance. Current validity is derived from changes to relevant inputs. |
| Field provenance | The authoritative authoring location or extractor for each field; generated copies cannot become competing authorities. |

Use one logical catalog with one authoring home per fact. Keep package-module
purpose, owner, and test declarations in `architecture_modules.json` while it
is their existing authority. Add equivalent declarations for uncovered file
types in subsystem-owned metadata and generate a unified view. Reuse existing
feature, schema, proof, and runtime registries by reference. Feature ownership
and file/domain stewardship are distinct relationships; expose disagreements
instead of silently copying one over the other. Do not manually repeat
their values in a new all-files manifest. Metadata may be physically partitioned
by subsystem to avoid one shared file becoming a write bottleneck.

Keep five distinct record shapes in that unified view: canonical file meaning,
typed relationships, change obligations, review observations, and generated
inventory. The first describes intended responsibility; observations record
what was checked at a particular revision. Generated paths and hashes are not
hand-authored meaning. Audit findings and runtime status reference the canonical
record instead of copying and independently editing its purpose or owner.

Each record must explain the actual file, not repeat a generic phrase such as
"supports Agent OS". Generated families can inherit a reviewed template, but
the resolved record must identify each output's particular role and producer.
A screenshot, for example, needs the scenario or evidence it represents.
Historical documents explain what decision or evidence they preserve without
being relabeled as current instructions. Purpose describes intent; observations
of present behavior are separate when implementation disagrees with that intent.

Generate browsable documentation and a bounded per-path lookup from the same
catalog. Agents must be able to ask why a file exists, what relies on it, and
what obligations its proposed change creates. Direct source inspection remains
available when the catalog is incomplete. Catalog files also have purpose
records, but bind their verification externally to the Git tree; never require
a file to embed its own content hash or the hash of its containing commit.

### Derive requirements for a change from those records

A purpose sentence is useful but cannot determine all consequences. Combine
the purpose record, typed relationships, applicable rules, and the actual diff
to produce an explicit change-impact result through the existing pipeline:

- `manifest.py:generate_manifest` owns committed before/after identities and
  add, edit, rename, copy, delete, mode, binary, and generated-file observations.
- `test_impact.py:file_obligations` and `plan_release_impact` own existing
  artifact-to-proof selection, including consumers of non-code files.
- `test_impact.py:merged_support_checks` and `referenced_checks` preserve the
  trusted check definitions and consumers against candidate edits.
- `proof_stages.py` owns where evidence must be collected; the architecture
  projection and existing planner expose the requirements before execution.

Extend those inputs and outputs with purpose and maintenance obligations. Do
not build a second impact engine. The new result supplements behavioral
acceptance and existing proof; it does not replace them with a documentation
checklist. Preserve the existing treatment of both old and new paths and the
retained proof for deleted protected modules. Review the documentation and
corpus short-circuit in `plan_release_impact` when adding semantic documentation
obligations; ordinary prose edits must still have proportionate proof.

Each resulting obligation states its trigger, affected file or runtime
contract, source evidence, required action, proof, execution stage, and the
condition that closes it. Give each relation type explicit traversal and
invalidation rules, with cycle handling and bounded expansion. If the bound
prevents a complete answer, report the missing coverage and remedy. Never
silently truncate obligations or fall back to the entire suite. Examples:

| Change | Obligations to resolve |
| --- | --- |
| Add or change a runtime entry point | Define its purpose; check callers, configuration, startup, relevant reference docs, and behavior proof on supported hosts. |
| Change an event or persisted schema | Identify producers, readers, old-data and restore paths; perform compatibility and migration checks at the proper stage. |
| Change a generator or its inputs | Rebuild affected outputs, verify their consumers, and update the generated catalog view. |
| Change a scheduler, image, host, or storage path | Identify maintained capabilities that rely on it, including Graphmart; verify job placement, access, outputs, and continuing health. |
| Rename or remove a file | Preserve identity or record explicit retirement; resolve imports, dynamic registrations, scripts, links, manifests, and relevant external consumers. |
| Change only explanatory text | Check the claims and affected links; select additional proof when the text changes an operational contract or executable example. Avoid unrelated runtime tests. |

Before execution, derive a provisional set from intended paths and interfaces.
After edits, derive it from the real diff. At landing, recompute against the
composed candidate and current main. The agent can finish an obligation by
updating the affected artifact, demonstrating compatible unchanged behavior,
or obtaining an allowed explicit exception. Merely checking a box or restamping
a review date is not evidence. Preserve valid existing purpose wording when a
change does not alter responsibility; require evidence review, not prose churn.

Read established obligations from the trusted base and combine them with new
candidate relationships. Removing a test link, dependency edge, or risk label
in the same change must not silently erase the old obligation. Such changes
need explicit retirement or compatibility evidence under the existing review
and authority rules. The same principle applies to changes to the catalog
schema, extractor, validator, and obligation generator. No catalog entry can
grant broader permissions or override a protected rule.

An unresolved or dynamic dependency must remain visible. Apply the existing
risk rules: uncertainty about a required safety or compatibility check prevents
claiming it passed; a low-risk unresolved explanatory link can become a bounded
review obligation. Do not turn every missing advisory edge into a repository-
wide stop or silently declare the impact set complete.

At program completion, enforce exact coverage of the current tracked tree:
no missing paths, duplicate identities, stale paths presented as active, or
unreviewed purpose statements. During migration, report all gaps and require
coverage for new files and files changed in the audited areas. Expand those
areas until the coverage gate applies to the whole repository.

### Retrieval and change impact

Extend the existing corpus and architecture projection to answer these tasks:

- Find the implementation of a capability or error.
- Find the public entry point and its transitive callers or consumers.
- Find required proof, fixtures, deployment surfaces, and platform constraints.
- Find the accepted decision behind an unusual behavior.
- Find all affected contracts, tests, generated outputs, and documentation.
- Find who is currently changing a shared interface and what is expected to land.

Start with exact path and symbol search, the existing corpus's lexical retrieval,
and `repository_index.py`'s base-bound static facts. Extend that index where
needed instead of creating a competing syntax/import cache. Resolve references
using language-aware tools where justified. Annotate each edge with how it was
obtained: static import, symbol reference, declared dependency, or observed
runtime call. Keep dynamic
or unresolved edges explicit; a call graph is incomplete in Python.

Use commit and content digests, source spans, producer version, build time, and
invalidation rules for derived data. Return a concise answer with source links,
known gaps, and an expansion option. Include relevant uncommitted changes as a
clearly separate local overlay. Never present an index from another revision
as current. If indexing fails, direct source reading must remain usable.

Semantic embeddings and a graph database are optional later choices. Adopt
them only if they improve the local evaluation enough to justify maintenance,
privacy, latency, and indexing costs. A useful graph does not require a new
database service. Tool adapters may expose the same read-only contract through
CLI and MCP so different models obtain the same facts.

### Task context

Before a task, assemble its accepted outcome, base revision, relevant subsystem
contracts, changed or likely affected symbols, applicable rules, proof commands,
and unresolved dependencies. This packet should link to original evidence.
It must not claim completeness merely because a retrieval budget was filled.

After context compaction or a handoff, reload the task revision and current
checkout, and reconcile changes since the packet was assembled. Keep the
durable handoff in the existing task record: decisions, affected files,
completed proof, remaining work, and the next action. Private memory can help
find evidence but is not required to perform the task.

## How every file will be audited

Begin with the census, then classify each artifact as active source, active
test, current reference, procedure, generated output, vendored dependency,
historical evidence, superseded proposal, or unresolved. Classification is a
review result, not a guess based solely on a directory name or modification age.

Each audit record needs:

- Repository, path, Git blob, reviewed revision, and artifact kind.
- Subsystem and responsible maintainer role; temporary writer ownership is separate.
- Purpose and the accepted requirement or justified supporting role.
- Canonical purpose-record reference and the change obligations derived from it.
- Callers, dependencies, externally visible interfaces, and side effects.
- Linked current documentation and relevant decisions.
- Behavioral proof and its result, or an explicit evidence gap.
- Proposed action: keep, correct, document, consolidate, retire, or investigate.
- Findings linked to work in the graph, plus review provenance and invalidation inputs.

Generate path and blob fields. Reuse existing metadata for ownership and tests.
Do not ask models to copy large tables by hand. The record is an evidence
artifact; ongoing task states belong in the graph.

For each subsystem, follow complete paths such as request -> planning ->
execution -> proof -> landing -> release -> observed outcome. Examine normal,
rejection, interrupted, concurrent, and recovery behavior. Audit related tests
and documents in the same pass. A file containing several responsibilities may
participate in more than one review, with one accountable maintainer.

For large files, record reviewed symbol or line-span coverage against the blob.
Read manageable sections and preserve cross-section dependencies. A generated
summary is a reading aid, not evidence that those sections were reviewed.
Consolidate findings at subsystem boundaries to catch contradictions between
otherwise reasonable local reviews.

| Artifact | Required review |
| --- | --- |
| Runtime source | Trace entry points, state and effects; compare intent, implementation, callers, and focused behavioral proof. |
| Tests and fixtures | Identify what failures assertions detect, inspect isolation and realistic fixtures, check meaningful rejection paths, and look for tautological or disabled proof. Use targeted mutation checks only where they add evidence. |
| APIs, events, schemas, migrations | Identify producers and consumers, version compatibility, restored-state requirements, and migration or rollback behavior. |
| Commands, hooks, build and release files | Check actual entry points, environment assumptions, return codes, side effects, and their use in the supported workflow. |
| Reference docs and runbooks | Verify claims against the named revision and actual behavior. Exercise safe recipes in disposable environments; operations requiring live effects get an explicit proof plan. |
| Plans, decisions, and research | Establish proposed, accepted, implemented, superseded, or historical status with evidence; preserve useful rationale and link replacements. |
| Generated files | Identify inputs and generator, verify reproducibility where supported, and review the generator and resulting artifact role. |
| Images, fonts, and other binary assets | Verify consumer, purpose, provenance and licensing; inspect rendered assets when appearance carries meaning. Preserve historical proof integrity. |

Use risk, incident history, dependency centrality, and change frequency to order
the audit. Risk changes the order and depth of verification; it does not remove
low-risk files from the completion denominator.

## Safe cleanup and refactoring

First identify candidates with exact-content hashes, syntax-aware clone
detection, overlapping responsibilities, change history, and usage analysis.
Repeated syntax can be deliberate, and different-looking implementations can
be competing versions of the same policy. Review both forms.

For apparently unused code, inspect command registration, imports, reflection,
plugins, scheduled jobs, external API consumers, tests, persisted events,
restore paths, and platform-specific entry points. Lack of recent execution or
references is insufficient evidence to delete migrations or recovery code.

For obsolete documentation, mark historical or superseded status and provide a
replacement link. Exclude it from default current-guidance retrieval while
keeping it explicitly searchable as history. Preserve frozen review checksums,
acceptance artifacts, and provenance. Avoid bulk moves merely to tidy the tree;
moves must update links, manifests, and consumers.

For code retirement, use a bounded change with dependency evidence, behavior
checks, and a recovery path. Version control preserves removed code; leaving
another importable copy in an `old/` folder often preserves the ambiguity too.
Deletion of unrelated worktrees, branches, durable data, or protected records
requires its own authority and is not part of this proposal's execution today.

Prioritize refactors that reduce the amount of code an agent must understand to
make a correct change. Candidate measures include fewer cross-boundary callers,
fewer cycles, clearer effect ownership, independent tests, and reduced repeated
mistakes. Line count and complexity inform the investigation but are not the
objective. Extract cohesive behavior from large modules only after identifying
stable boundaries and the proof that must remain true.

Separate mechanical moves, behavior changes, and deletion where practical.
Use compatibility adapters only when needed and give them an explicit removal
condition. A refactor is complete when callers have migrated and obsolete paths
are gone, not when a new abstraction exists beside the old one.

## Concurrent agents and models

Keep one writer for a shared file, invariant, schema, or strongly coupled
behavior at a time. Independent subsystems can proceed in parallel once their
interfaces and integration order are clear. The proposed team protocol does
not authorize spawning agents in this research turn.

Each task carries its base revision, requirement IDs, writable paths, shared
interfaces, dependencies, expected proofs, and integration owner in the graph.
Surface overlapping work before edits. Use existing claims or leases where
available; define expiry and recovery if extending them. A claim helps avoid
conflicts but does not replace authorization or the landing lock.

Changes to shared interfaces need agreement in the task contract and explicit
consumer tasks. A newly discovered assumption must reach affected tasks as a
durable decision. A clean textual merge does not establish compatibility.
The landing tool remains the only mechanical authority for composing and
pushing; it checks the composed candidate against current main.

Independent reviewers should inspect original evidence, not only the author's
summary. Use a fresh reviewer context for high-risk or cross-boundary findings,
with a different model when it helps expose correlated mistakes. Model
diversity is not a substitute for tests or an authority boundary. Avoid repeated
review rounds without a concrete unresolved finding.

## Keeping the knowledge accurate

### Planning must establish a feasible path to the outcome

Before expensive execution, a plan must account for every accepted requirement,
its dependencies, existing implementation to reuse, intended change, affected
consumers, writable scope, execution environment, and observable proof. An
artifact may already exist or be an explicit output of a predecessor task; a
future dependency is not automatically a missing dependency.

Use representative planning failures as replay cases. Check both admission and
whether the admitted plan can reach a verifiable result. A syntactically valid
plan that omits integration, selects an unavailable proof environment, or asks
review to confirm something it cannot observe has not passed this test.
Measure correction turns, requirement loss, preventable downstream rejection,
and eventual successful delivery. A lower planning rejection rate alone can
hide weaker checks.

### Discover predictable failures before long execution

For each repeated failure, identify the earliest stage that had enough evidence
to detect it. Reuse the rule registry's existing `earliest`, `stage`, and `late`
fields. Exercise the check in that stage through the actual planner or executor
path; the existence of a helper or registry entry is insufficient.

Early checks should cover scope consistency, proof declarations, test selection,
required commands and dependencies, realistic fixtures, and the intended host
and environment. Run a small representative proof path before committing to a
long build. Recheck volatile assumptions before execution. Final proof on the
composed candidate remains necessary for defects introduced by implementation
or intervening changes.

Retain implementation commits, completed task outputs, failure diagnostics,
accepted decisions, and evidence through the existing task and run records.
After failure, reuse only work whose inputs, dependency contracts, environment,
and authority remain valid. Recompute affected proof and resume the affected
step through supported recovery. Do not make agents recreate already-valid
work because a late-stage record or worker session disappeared.

Measure time and resources spent before a preventable failure, repeated work
after it, retained valid outputs, and time to recovery. Distinguish an early-
detectable planning or environment error from a genuine implementation defect.

### A delivered feature has continuing operational obligations

Record each maintained capability's runtime entry points, jobs and schedules,
data producers and consumers, schemas, resource bounds, supported hosts,
maintainer role, health checks, recovery path, and intentional retirement state.
These obligations are part of the feature and its change-impact analysis.
Changes to a host, database, event schema, storage path, or scheduler must expose
the affected capabilities before the change lands.

Represent resources that are not files through stable logical identifiers in
the existing capability and runtime contracts. Each required job, schema,
configuration key, host placement, persistent output, or external consumer
needs these declared fields: capability and maintainer; applicable deployment
surfaces; source files that install, configure, produce, or consume it;
observation method; acceptable freshness or availability; and recovery route.
Store secret references, never secret values. Link file records to these
resources through explicit relation types such as `installs`, `configures`,
`produces`, `consumes`, `documents`, and `proves`.

Keep observed installation, source-data freshness, and service health in
timestamped runtime evidence, separate from the required configuration. Wire
these contracts and their checks into the pilot in phases 1 and 2. Phase 5
extends their coverage and operational measurement; it is not the first point
at which the audited features gain maintenance protection.

Keep the historical fact that a capability was delivered separate from its
current condition: healthy, degraded, unobserved, or intentionally retired.
Health evidence expires according to the capability's operating requirements.
A maintenance failure changes current condition and creates actionable work;
it must not leave a permanent green completion label or cause the planner to
treat the capability as something that has never been built.

The full maintenance loop is observation, detection, assignment, bounded repair,
and verification. Use the existing work graph and attention mechanism for
unresolved failures. A stale badge that nobody visits does not close this loop.
Observe the monitor itself independently where a shared failure could disable
both the feature and its checker.

### Graphmart is the first maintenance acceptance case

At `8c60fab2`, source inspection establishes the following:

- `tools/install-factory-report.py` installs a macOS LaunchAgent that refreshes
  the report every 24 hours. `docs/OPERATIONS.md` still documents this mechanism.
- `agentos/pulse.py` reports data older than 36 hours as stale, and
  `tests/test_pulse.py` verifies that behavior with disposable report fixtures.
  This proves stale classification, not that a scheduler remains installed or
  that anyone detects and acts on a missed refresh.
- The documented source path describes a live SQLite graph, while
  `tools/graphmart.py:build_mart` also supports the native PostgreSQL path.
  The documentation therefore omits supported implementation behavior.

These are source findings consistent with a maintenance gap. The exact
historical outage sequence and current deployed state need separate runtime
evidence; this inspection does not establish either.

The pilot must trace the whole maintained feature: source graph, snapshot,
mart refresh, scheduled execution, persisted output, Pulse response, freshness
observation, and recovery. Require these acceptance cases:

1. A deployment or host migration preserves the required refresh job, input
   access, persistent output, permissions, and consumer path.
2. Supported schema and data changes still produce a meaningful report, with
   representative values checked through the consumer surface.
3. A missed refresh, absent scheduler, or unavailable report changes health and
   reaches an accountable repair path within the declared detection window.
4. A newly generated report over stale source data cannot pass solely because
   its output timestamp is recent; include source freshness evidence.
5. Recovery restores current useful output and clears the finding only after
   verification. Retained implementation and valid data are reused.
6. Tests prove the failure and recovery transitions in disposable environments.
   Live checks observe normal operation; production fault injection requires
   its own authority. Lifecycle proof includes subsequent scheduled operation
   and deployment changes, not only one successful manual refresh.

Add fast checks to the existing change and proof path, rather than a parallel
set of gates agents have to remember:

1. Every new or changed artifact is covered by a subsystem and audit obligation.
2. Referenced paths, symbols, tests, commands, and generated outputs resolve.
3. Generated references and entry-file mirrors match their sources.
4. Approved dependency constraints hold, with existing debt made explicit.
5. Changed APIs, behavior, schemas, and commands flag their documentation and
   consumer contracts for review.
6. Historical evidence cannot silently become current instructions.
7. Completion claims bind to the requirement, tested revision, relevant runtime
   surfaces, observation time, and evidence result.

Link and symbol checks prove structure. Behavioral checks prove specific
claims. Semantic review handles intent and explanation. A modified timestamp,
a valid link, or a model saying a document is accurate proves none of the other
layers. Do not let an agent clear a documentation obligation merely by
restamping its review date.

Invalidate an audit when its file, relevant contract, dependency, or proof
changes. Do this incrementally rather than invalidating the entire repository
on every commit. New files enter the coverage denominator immediately. At
program closure, reconcile the baseline with current main and audit all changed
or added affected artifacts. A moving repository must not make completion
either imaginary or permanently unreachable.

Roll out new checks with actionable failure messages and valid-use tests.
Advisory checks may first run in observation mode; existing safety gates stay
enforced. Baselines can prevent new debt while old debt is repaired, but a
frozen baseline is not completion. Measure false refusals, check latency, and
manual workarounds so enforcement does not become another source of mistakes.

## Proposed delivery sequence

Each row produces a reviewable result. Brian's November 8 continuous-completion
instruction supersedes the earlier milestone pauses. Report checkpoint evidence
and continue the authorized work; the execution checklist records current scope.

The initial investment was a small implementation and comparison. That comparison
did not meet its promotion rule. Brian then authorized the full file-purpose
audit with optional assistance and no new blocking rules. The criteria below
remain the basis for evaluating agent benefit; the broad audit does not turn the
negative comparison into a pass or authorize an untested enforcement rollout.

| Phase | Bounded implementation | Evidence required before expanding |
| --- | --- | --- |
| 0. Establish a comparison | Use session logs joined to recorded outcomes to select failures and successful controls. Freeze revisions and intended outcomes. Separate development cases from six short held-out tasks: two planning, two late-failure/recovery, and two maintenance/change-impact tasks. | Reproducible cases with known expected outcomes, valid-change controls, a baseline, coverage limits, and comparison rules fixed before tuning. |
| 1. Deliver the first usable catalog slice | Review about 15–30 files spanning Graphmart's source, scheduler, consumer, tests, documentation, and configuration, plus the planning/proof touchpoints needed for the chosen tasks. Add a bounded purpose lookup and source-binding checks through existing metadata. | Every selected file has a specific, source-supported purpose. A fresh agent can find its role and consumers. Stale, duplicate, missing, and unjustified records are detected. The slice is useful without private memory. |
| 2. Make it affect real changes | Connect those records to the existing impact planner. Exercise add/edit/rename/delete, generated-output changes, stale evidence, and removal of catalog edges. Keep new advisory checks in observation mode while validating them. | All selected bad cases produce the required obligation at the earliest feasible stage; valid counterparts pass. Checks are reached through the ordinary planner and gate, not only helper tests. Recovery retains valid work and reruns affected proof. |
| 3. Compare actual agent work | Run the held-out short tasks with the current workflow and with the pilot, in fresh sessions at the same task revision. Include each model family used by the intended rollout. Bound attempts and run time equally, and repeat pairs before treating a difference as useful. | Fewer targeted mistakes or repeated work on the observed cases, no new task-success regression, no acceptance-rule bypass, and measured overhead within the pilot limit. Small-sample results permit only bounded expansion, not a claim of general reliability. |
| 4. Prove maintained operation | Apply the Graphmart maintenance contract through the normal release path. Prove failure/recovery in disposable environments and observe normal scheduled output after deployment. This observation can overlap phase 3. | Fresh source data reaches useful output and the consumer; missed refreshes reach a repair route; recovery clears only after verification. Observe at least the next normal scheduled refresh. A manual refresh or simulated clock alone cannot establish this. |
| 5. Expand by complete subsystem | First apply the proven method to the next planning and proof/release areas. Then audit roughly 50–100 files per batch, grouped around complete behaviors. Repair, document, consolidate, or retire findings in separate bounded changes as appropriate. | Each batch preserves earlier pilot results, has specific purpose coverage and current evidence, and passes its behavioral checks. Measure rework, false blocks, and upkeep cost. Reserve new tasks for validation as the design changes. |
| 6. Close coverage and keep it current | Reconcile the census with current main, cover added and affected files, resolve in-scope defects or explicit deferrals, and make incremental validation part of ordinary changes. Complete the existing knowledge program's live deliverables. | All current tracked files have reviewed purposes and dispositions; the full acceptance criteria below pass; normal changes preserve the catalog and maintained capabilities. |

The file counts bound the initial investment and batch size, not the dependency
analysis. Record external-to-slice dependencies explicitly. If a credible pilot
requires a larger boundary, revise that boundary with its reason before doing
the extra work. Never omit a dependency to stay under a convenient file count.
Every repository file remains in the final scope.

### Decide whether to expand after every increment

Use one result record in the existing task record: candidate and baseline
revisions, behavior demonstrated, failed cases, operator corrections, elapsed
run time, repeated work, added check time, and the next permitted scope. A
successful documentation commit is not evidence that the proposed system works.
The checks run while editing this proposal validate those repository changes
only. Checkpoint 0 established a six-case, fifteen-check regression baseline and
reserved the future agent tasks. The execution checklist carries the current
catalog implementation and proof results. Those results are separate from the
still-unperformed agent comparison.

The first [read-only session-analysis pilot](2026-11-07-session-log-analysis-pilot.md)
has now run with Inspect Scout and local SQL. It supplies concrete cases and
demonstrates why keyword matches and adjacent unanswered messages cannot be
treated as failure verdicts. Its 12 evidence-handling controls, four existing
counter tests, and two portable-timeout controls passed. This is progress on
baseline analysis, not proof of the proposed catalog or change-obligation system.

For the pilot, propose a maximum of ten seconds of additional warm local
metadata/impact-check time, measured separately from existing behavioral proof.
Publish actual times and the measurement environment. A different budget must
be set before the relevant comparison, with a concrete reason. Do not adjust
the limit after seeing an inconvenient result.

Stop expanding and revise the small implementation if any of these occurs:

- A required dependency or maintenance obligation is missed in the known cases.
- A candidate can remove its own required proof by changing catalog metadata.
- Valid-change controls are blocked, or the new checks exceed the declared
  overhead limit.
- Agent comparisons show no useful reduction in the targeted mistakes or
  repeated work, or introduce a task-success regression.
- A small follow-up change already leaves the catalog or Graphmart stale.

Continue fixing the pilot within its bounded scope; do not compensate by
writing hundreds of more records. If the evidence remains inconclusive, add
targeted observations or revise the method before expansion. Once a validation
case is used to tune the implementation, retain it as a regression case and
replace it in the held-out set. The 50% reduction target below needs a larger
comparison; early pilot success does not establish that target.

Land each increment separately through existing checks. Keep the prior valid
catalog and runtime evidence available. If a newly introduced optional check
is defective, return only that check to observation mode through the approved
change path while repairing it. Existing safety and proof requirements remain
in force. An implementation that is merely in observation mode cannot claim
that it enforces the corresponding requirement.

### Protect current reliability while testing improvements

Use historical logs to identify a specific mistake and successful work that a
candidate change must preserve. Join the episode to actual requirements,
candidate revisions, proof, and outcomes. Keep duplicated history, deliberate
negative tests, correct refusals, routine polling, and incomplete records out of
defect counts unless contextual evidence supports the classification.

For new checks, first report what they would flag without refusing any work.
Replay them against confirmed successful tasks and corrected failures. Require
zero unjustified refusals in the pilot's valid controls and no observed task-
success regression before expanding. This bounded evidence does not prove zero
future errors; keep measuring false blocks and recovery cost during rollout.
If the candidate adds failures or unnecessary questions, revise or remove it.

Prefer a better existing command, fixture, default, plan compiler, or diagnostic
when it fixes the cause. Add a blocking rule only when its benefit is established
and a simpler repair cannot provide the needed behavior. An LLM's interpretation
of a transcript is an investigation lead, not authority to refuse, approve,
reopen, or close work. Missing analysis data must degrade the analysis rather
than create new failures in the coding workflow.

Session logs are the main source for finding repeated errors, late discovery,
missed warnings, unanswered questions, needless approvals, and effective
recoveries. Preserve references and uncertainty. Link to the existing graph
and runtime evidence so a claim of success, an absent log, or a merely current
timestamp cannot substitute for a verified outcome.

Use precise phrase families to find high-value review candidates, including
"I made a mistake", "I was wrong", "I misread", and "my typo". Mine repeated
word sequences and semantic variants around those passages, then group the
complete exchanges by cause, corrective action, and outcome. Keep self-correction,
rework, uncertainty, and user correction separate. Exclude quoted examples and
count repeated mentions separately from incidents. The
[phrase-map trial](2026-11-07-session-log-analysis-pilot.md#phrase-families-and-correction-language)
found useful correction messages and a concrete false match; it remains a
diagnostic aid and supplies cases for validation, not a new enforcement rule.

A broad feature pause is an option, not yet a decision in this conversation.
The recommended default is to let unrelated work continue while reserving each
audited subsystem. Keep tightly coupled foundational changes serial. If the
actual conflict rate makes rolling review ineffective, agree on a bounded
freeze for the affected interfaces. Do not change Brain policy merely because
an older note says it was paused.

Estimate total effort after the pilot measures semantic review, proof,
integration, and rework rates. Publish those separately. File count alone cannot
predict the time to understand a state machine or validate a recovery path.
Budget for cross-subsystem review and new changes during the audit; do not
report only the cheap inventory work as progress.

## Acceptance and evaluation

Use clean sessions with private memories and old transcripts unavailable. Run
the same tasks against the same repository revisions and environments. Include
each agent/model family actually used for this repository. Record versions,
tool availability, context budget, and test environment, and separate setup
failures from task failures.

Build the evaluation set from real mistakes and additional controlled cases:
wrong checkout, obsolete guidance, hidden callers, wrong proof selection,
duplicate implementation, concurrent interface changes, interrupted tasks,
compaction, uncertain runtime state, and unsupported completion claims. Include
tasks whose correct answer is that evidence is missing or the answer lies
outside the repository.

Compare the current workflow with proposed knowledge and retrieval, then with
enforcement where relevant. Keep a hold-out set separate from the failures
used to tune instructions. Repeat trials to estimate variance. Report results
per task type and model, not just a pooled average. Do not change thresholds
after seeing the hold-out results; expand the sample if it is inconclusive.

Proposed criteria to ratify before the pilot:

- **Complete accounting:** 100% of tracked files on the closure revision have
  a specific reviewed purpose, exactly one canonical current record, a current
  disposition, and appropriate evidence. Generated families can share generator
  proof, but every output has a resolved file-specific purpose. Generic labels
  and unknown purpose do not count as complete.
- **Change obligations work:** representative add, edit, rename, remove,
  generator, schema, and deployment changes produce the required updates and
  proof with reasons. Tests also show that unrelated obligations stay excluded.
  Deleting a catalog edge cannot erase required proof, and concurrent changes
  cannot land using a stale impact result.
- **Usable contracts:** every active subsystem has an accountable maintainer
  role, entry points, effects, dependencies, documentation, and proof guidance.
  Unknown values remain visible until resolved.
- **Meaningful correction:** all confirmed in-scope defects are fixed and
  verified, or Brian explicitly defers them. A deferred defect remains visible;
  documenting it does not count as repairing it.
- **Behavioral enforcement:** seeded violations of critical authorization,
  stale-evidence, and completion rules are rejected; corresponding valid cases
  pass. Check both false acceptance and false refusal.
- **Better planning:** replay the known planning failures and verify complete
  requirement coverage, feasible execution, and reviewable proof. Report
  correction turns and downstream success, not admission rate alone.
- **Less late rework:** replay known early-detectable failures and prove they
  are caught before long execution. Measure wasted run time and duplicate work;
  demonstrate recovery that preserves valid outputs and reruns affected proof.
- **Maintained capabilities:** Graphmart passes its lifecycle cases, including
  scheduled operation, dependency changes, fresh input, detection, and verified
  recovery. Apply equivalent obligations to every active capability.
- **Fewer agent mistakes:** aim for at least a 50% reduction in the targeted
  knowledge and coordination mistakes on held-out work, without reducing task
  success. This is a proposed product target, not a research prediction.
- **Credible comparison:** choose sample size and repeated runs after the pilot
  establishes baseline rates; report uncertainty. Run only with authorized
  models and resources. Do not extrapolate one model's result to every model.
- **Lower supervision:** count operator corrections and owner decisions
  separately; report them per successfully completed task.
- **Sustainable upkeep:** measure extra check time, false refusals, context
  volume, time to first relevant source, integration rework, and maintenance
  effort. Define acceptable overhead before broad rollout.

Retrieval scores and documentation coverage are intermediate measures. The
primary result is a correct, integrated, honestly reported outcome with fewer
avoidable interventions.

The independent review adds three required integration scenarios:

1. **Mixed artifacts:** add source, a fixture, generated output, an asset, and
   configuration; rename one file and remove another. Check unique purpose
   coverage, old consumers, generation, provenance, and appropriate document
   review. A harmless prose correction receives proportionate checks.
2. **Concurrent edits and metadata removal:** compose a schema change with a
   consumer change that also removes a dependency or required test link. Keep
   the trusted obligations, invalidate affected stale evidence, and require
   consumer proof. Preserve validity of unrelated records.
3. **Graphmart maintenance:** exercise host/configuration changes, an absent
   scheduler, fresh output from stale source data, and recovery in disposable
   environments. The ordinary impact path must select the checks. Observe
   subsequent scheduled output through the declared runtime route.

## Failure modes this proposal must survive

| Failure | Design response |
| --- | --- |
| Agents confidently summarize incorrect behavior | Compare accepted intent, callers, implementation, and independent behavioral proof; preserve disagreement. |
| Every file has metadata but nobody understands the system | Audit end-to-end behavior and evaluate fresh agents doing real tasks. |
| Old plans overwhelm current guidance | Typed lifecycle, replacement links, current-by-default retrieval, and visible source dates. |
| A static graph misses dynamic users | Record unresolved edges, inspect registrations and runtime evidence, retain raw-source exploration. |
| The index is stale or unavailable | Revision and content binding, clear degraded status, incremental rebuild, and direct-reading fallback. |
| Auditing a moving target never finishes | Fixed baseline, incremental invalidation, current-main reconciliation, and temporary ownership of coupled changes. |
| Reviewers share the author's false assumption | Fresh-context review of original evidence and tests that challenge the disputed behavior. |
| Agents optimize for the visible test or mutate their own acceptance rule | Hold-out tasks and governing protected proof; changes to critical acceptance follow existing authority. |
| New gates produce excessive blocks | Valid-use tests, observation before enforcing new advisory checks, clear remedies, and overhead measurement. |
| A new registry becomes another conflicting source | Extend existing authorities and generate projections; avoid duplicate status and ownership stores. |
| A clean Git merge hides semantic conflict | Shared interface contracts, explicit consumer tasks, and proof on the composed candidate. |
| An archive becomes a second active implementation | Remove executable reachability, retain historical retrieval explicitly, and update all references. |

## Open discussion and next action

Brian answered the failure-case question: prioritize common planning failures,
late failures that cause long work to be repeated, and Graphmart's loss of
maintained functionality. These now define the pilot and explicit acceptance
criteria above.

Brian also required a documented purpose for every single file and use of that
data to define change requirements. The purpose catalog and obligation rules
above make that requirement explicit. An independent agent reviewed the proposal
at `903e062f`. The [review and integration record](../reviews/2026-11-07-agent-codebase-audit-proposal.md)
preserves four findings, their source evidence, and the corresponding proposal
changes. These are design corrections; implementation and behavioral acceptance
remain work for the program.

The development-policy question remains open: should feature work continue
with subsystem reservations, pause for the audit, or be decided after reviewing
the findings? No answer is assumed to authorize a pause, a deletion, a new
service, or new spend. The proposal can be assessed without those changes.

Accepted outcomes and explicit invariants define intended behavior; implementation
is evidence of present behavior. The active execution record is the linked
checklist. Each checkpoint records its implementation, verification limits,
ownership, and next bounded step there. Work continues under Brian's November 8
completion instruction; a stale research paragraph must not determine the
current work status or cause a completed step to be repeated.
