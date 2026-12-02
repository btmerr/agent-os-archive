# Agent OS visual harness: the Visual Time Machine and Agent Blame

**Date:** 2026-07-31

**Status:** Product direction and future implementation plan

**Authority:** Brian's stated product direction; this memo records the idea but
does not itself authorize implementation or change backlog priority.

## Executive thesis

Agent OS should become the best visual, multi-model agentic development
harness: a beautiful creative environment for interactively or autonomously
building visual software such as web apps, games, iPhone and iPad apps, and
design tools.

The product should feel lovingly designed and unusually polished. Its engine
can remain sophisticated—multiple model providers, bounded execution,
worktrees, containers and VMs, checkpoints, verification, review, routing,
recovery, and provenance—but that machinery should provide power behind the
scenes rather than define the interface.

The most important trust loop is:

```text
See what changed
  -> understand why it changed
  -> recover a known-good result instantly
  -> tell Agent OS what must remain true
  -> safely let the agents continue
```

Two product capabilities make that loop concrete:

1. **Visual Time Machine:** recognize, compare, fork, or restore any meaningful
   visual version of the product.
2. **Agent Blame:** select a result and trace the human intent, agent turns,
   code and asset changes, review, and delivery decisions that caused it.

These are two views over the same causal substrate. Visual history answers
*what changed*. Agent Blame answers *why and through whose work it changed*.
Rewind answers *how to recover without destroying history*.

This is potentially a category-defining feature. Git can recover code, but
people remember the screen where the product still felt right—not the commit
hash. Visual rewind turns Agent OS's existing provenance machinery into an
immediate, emotional, user-visible reason to trust autonomous development.

## Product decision frame

### Settled by the owner

- Agent OS should win as a better agentic harness, not as a bring-your-own-agent
  gateway or an agent-to-agent protocol.
- Codex, Claude, Grok, Kimi, and future engines are interchangeable execution
  capabilities underneath Agent OS rather than peers that need to converse
  directly.
- Agents coordinate through durable artifacts and shared project state, not a
  network of agent chat sessions.
- The primary opportunity is visual software and visual project creation.
- Interface quality is a core product advantage, not a decorative layer over
  the backend.
- Complex orchestration should be hidden behind calm, direct, polished
  interactions.
- A user must be able to return to a known-good visual state after an agent
  loses the plot.
- The cause of a visual or behavioral change should be inspectable through an
  agent-aware equivalent of `git blame`.

### Open decisions

- The final public name for Visual Time Machine, Agent Blame, and a saved visual
  checkpoint.
- Whether the first product wedge is web apps only or web plus native Apple
  apps. The recommended first learning slice is web because rendered elements
  can be mapped to runtime and source identities most reliably.
- Default checkpoint frequency and retention policy.
- How much runtime state is captured by default versus only on explicit user
  request.
- The first commercial customer and pricing model.
- When element-level attribution is reliable enough to present without
  overstating causality.

### Evidence status

**Observed in the repository:**

- Agent OS already records append-only causal artifacts, exact revisions,
  execution runs, verification, reviews, receipts, and prompt references.
- Work revisions already demonstrate append-only undo rather than destructive
  mutation.
- Builds already provide a consumer-facing projection over the operational
  mission lifecycle.
- The prompt registry and flight recorder provide initial trajectory
  provenance.
- Existing proof tooling can capture browser and simulator screenshots, but
  these are ad hoc proof steps rather than first-class runtime artifacts.
- Historical backlog items `AOSV1-081`, `AOSV1-082`, and `AOSV1-083` describe
  checkpointing, forks, and candidate comparison. They are useful substrate,
  but they do not yet express this visual product experience.

**Reported by the owner:**

- Current AI agents periodically drift, regress good work, or pursue obviously
  poor directions.
- There is no strong visual multi-agent, multi-model harness in the owner's
  experience. T3 Code is the closest observed reference, but is perceived as a
  Codex-style interface with additional model support rather than this broader
  visual creation environment.

**Inferred:**

- A recognizable visual history should reduce the fear of allowing agents to
  work autonomously.
- Provenance becomes much more valuable when it is reachable from the produced
  interface rather than exposed only as an operational graph or evidence pack.
- Combining beautiful creation surfaces with reliable autonomous recovery is
  more differentiated than exposing more models or more agent dashboards.

**Unknown and requiring future validation:**

- How frequently other users experience this pain and whether it drives a
  buying decision.
- Whether people prefer automatic checkpoints, explicit milestones, or both.
- Which restore granularity—whole project, screen, component, behavior, or
  design decision—delivers the most value first.
- How much checkpoint storage and runtime reconstruction users will tolerate.

## The product we are building

Agent OS is not a collection of model chat windows. It owns the development
loop and gives bounded turns to whichever engine is best suited to the work.

```text
Work intent
  -> Agent OS plans, bounds, routes, and schedules
  -> one or more engines produce candidate artifacts
  -> Agent OS runs the actual product
  -> visual and behavioral observations are captured
  -> a human or evaluator compares, critiques, or annotates the result
  -> Agent OS corrects, integrates, verifies, and checkpoints
  -> the user accepts, continues, forks, or rewinds
```

Engines communicate through artifacts Agent OS owns:

- the current Work intent and approved constraints;
- repository and runtime state;
- candidate revisions and patches;
- rendered visuals and interaction recordings;
- annotations, critiques, and decisions;
- verification and review evidence;
- accepted conventions and protected qualities;
- receipts and restoration lineage.

The engine's internal complexity is an implementation advantage. The product
surface should emphasize the project, the result, and the next useful action.
It should not require the user to understand leases, graph nodes, prompt
digests, routing policies, or lifecycle states.

## Product principles

### 1. Visual output is the primary artifact

For visual projects, the main object is the running product and how it feels—not
the diff. Code, logs, prompts, and provenance remain available through
progressive disclosure.

### 2. The interface is a creative tool, not an operations console

Every state—starting, building, comparing, waiting, failing, recovering,
rewinding, and finishing—should be deliberately composed. Engine activity
should feel calm and legible even when the backend is highly concurrent.

### 3. Autonomy must be steerable and reversible

Agent OS should make aggressive exploration feel safe. The user can interrupt,
annotate, protect a quality, branch a direction, or return to a known-good
version without performing Git surgery.

### 4. Provenance must be causal and truthful

The system must distinguish direct observation from inference. It should never
claim that one line of code caused a pixel unless it has evidence for that
mapping. Ambiguous attribution is shown as ambiguous.

### 5. Restoration is append-only

Rewind creates a new project head derived from the selected checkpoint. It does
not reset, delete, or rewrite history. The abandoned exploration remains
inspectable and can be revisited.

### 6. Models are capabilities, not product architecture

Model identity can be shown when useful, especially in provenance and
comparison, but users should not need to manually wire agents together.
Routing should increasingly depend on measured results by task type.

### 7. Speed is part of the design

Checkpointing, comparing, restoring, and steering must feel immediate. Warm
runtimes, incremental captures, content-addressed storage, and background
projections exist to protect the interaction—not as infrastructure goals of
their own.

## Killer feature one: Visual Time Machine

### User problem

An agent can produce several good iterations and then damage the composition,
remove a useful behavior, overcomplicate the interface, or reinterpret the
goal. Tests may remain green. A Git history exists, but the user cannot easily
identify which commit represented the version they trusted.

The human memory is visual: “the version where the navigation still felt
right,” “the clean dashboard before it added all those cards,” or “the build
where the game movement finally felt good.”

### Core experience

Every meaningful Build result appears in a visual timeline. The user can scrub
through recognizable preview cards and inspect a version without disrupting
the current Build.

Any version can be marked **Known Good**. From that version the user can:

- compare it with the current result using side-by-side, overlay, or visual
  difference views;
- run or interact with it in an isolated preview;
- restore the entire project;
- fork a new direction;
- recover one screen, component, asset, or behavior when safely separable;
- ask Agent OS to fix forward while using the version as the reference;
- preserve selected qualities during later work;
- inspect what changed after that point and why.

The ideal interaction is recognition before analysis: the user sees the good
version first, then chooses how deeply to inspect its code or history.

### What a visual checkpoint actually contains

A screenshot is a visual reference, not a restorable checkpoint. A truthful
checkpoint binds as much of the following as the target supports:

- exact repository identity, base, commit/tree, and any captured in-progress
  patch;
- the Build, run, executor, engine, and session that produced it;
- screenshots at named routes, scenes, devices, viewports, and appearance
  settings;
- optional video or interaction trace;
- DOM, accessibility tree, native view hierarchy, or scene/object snapshot;
- source maps and stable component/object identifiers where available;
- build commands, lockfiles, toolchain and runtime fingerprints;
- container or VM image identity when used;
- test fixtures, seed state, local database snapshot, or simulator state when
  explicitly captured and safe;
- verification, review, and known limitation references;
- the intent, decisions, prompts, and corrections active at capture time;
- content digests for every stored artifact.

The product must label checkpoint strength honestly:

1. **Visual reference:** the image is preserved, but the old runtime is not
   guaranteed to reproduce.
2. **Code-restorable:** the exact source tree can be restored as a new head.
3. **Runtime-replayable:** source, dependencies, fixtures, and environment are
   sufficient to relaunch the captured state.
4. **Visually reproduced:** Agent OS relaunched it and observed that the
   required visual states still match within the declared comparison method.

These levels avoid making a promise that a screenshot or commit alone cannot
keep.

### Automatic checkpoint policy

Agent OS should create inexpensive checkpoints at meaningful boundaries, not
on every token or file write:

- before a broad redesign or uncertain experiment;
- when a runnable candidate first becomes available;
- after a user accepts or marks a result Known Good;
- before switching engines or recovery strategies;
- before integrating a selected parallel candidate;
- after an independently verified result;
- before a destructive migration or external side effect when capture is
  possible.

Users can also save one explicitly. Automatic retention should preserve
accepted and Known Good versions indefinitely, deduplicate identical content,
and expire low-value intermediate captures according to visible policy.

### Visual protection and drift

A Known Good version can become a reference for future work without freezing
the product. The user can mark a quality such as:

- preserve this navigation structure;
- keep this visual language;
- do not remove this interaction;
- maintain these responsive states;
- this screen may change, but these controls must remain available.

These protections become explicit constraints in subsequent Work rather than
silent memory. Automated visual comparison can flag material divergence, but a
pixel score must never become the sole definition of quality. Responsive
reflow, content variation, animation, accessibility, and intentional redesign
require semantic and human judgment.

When divergence is large, Agent OS can pause or preserve both directions:

> This build passes its checks, but it diverges substantially from your
> known-good visual. I preserved both versions. Compare, continue, restore, or
> tell me which qualities to keep.

## Killer feature two: Agent Blame

### Product question

Agent Blame should answer questions ordinary Git history cannot:

- Why does this look or behave this way?
- Which instruction introduced it?
- Which model implemented it?
- Was it part of the original change, a correction, or a review fix?
- What did the reviewer observe?
- Which exact visual version first contained it?
- What else depends on the same decision?
- Can I undo this without losing unrelated good work?

“Blame” is a useful internal name because developers immediately understand the
analogy. The user-facing action may be the calmer **Why did this change?**

### The causal chain

Traditional `git blame` points to the last commit touching a line. Agent Blame
traces the full chain:

```text
Owner intent
  -> planning and decomposition
  -> delegated Build and authority
  -> engine/model/session and exact prompt version
  -> code, asset, and configuration changes
  -> corrective turns and interventions
  -> rendered result and first visual appearance
  -> verification and independent review
  -> selection, approval, and delivery
```

Attribution is not simply “Claude did this.” A result may originate in Brian's
direction, be decomposed by one model, implemented by another, corrected by a
third turn, accepted after a reviewer finding, and delivered by policy. Agent
OS should show that shared causal responsibility rather than assigning false
authorship to the last writer.

### Core interaction

From a running preview or saved visual, the user selects an element, region,
screen, scene object, or observed behavior and chooses **Why did this change?**

Agent OS responds at the strongest supported attribution level:

- **Exact:** stable runtime/source identity and diff provenance establish the
  mapping.
- **Strongly associated:** the element belongs to a component or file changed
  only by the identified Build, but direct pixel-level causality is unavailable.
- **Candidate causes:** several changes plausibly contributed.
- **Unknown:** Agent OS lacks enough capture data and does not invent an
  explanation.

A useful explanation might read:

> The mobile navigation changed in Build 142 while implementing your responsive
> redesign. Claude produced the first version; Codex later corrected its
> accessibility behavior after review. The visual change first appeared here.

The explanation links to the relevant visual before/after, Work instruction,
decision, candidate diff, prompt/trajectory references, review, and resulting
state. The immediate actions are:

- compare before and after;
- restore this version;
- recover just the affected component when safe;
- fix forward;
- fork from before the change;
- preserve the old behavior in future Builds.

### Platform attribution strategy

Element-level attribution varies by platform and must be earned incrementally.

- **Web:** begin with route, DOM node, accessibility identity, component owner,
  CSS source, and source-map metadata captured with the screenshot. This is the
  strongest first platform.
- **Native Apple:** begin at Build, screen, accessibility identifier, and source
  file/component level. SwiftUI element-to-source causality is less direct, so
  the product should not imply pixel-level certainty prematurely.
- **Games:** use scene, entity, prefab, asset, and script identities supplied by
  an engine adapter.
- **Design tools:** use document, page, layer, component, and operation IDs from
  the tool's object model.

Build-level and screen-level Agent Blame are valuable before perfect
element-level mapping exists.

## One substrate, several product experiences

| Capability | Primary question | Required substrate |
| --- | --- | --- |
| Visual history | What did the product look like then? | Rendered captures bound to exact project state |
| Known Good | Which state does the owner trust? | Append-only owner designation |
| Compare | What changed visually and behaviorally? | Reproducible captures and semantic/visual differencing |
| Agent Blame | Why did this change? | Causal projection across intent, runs, diffs, and observations |
| Rewind | How do I safely go back? | Restorable source/runtime snapshot and new-head creation |
| Fork | What if we explore from there? | Independent run identity, environment, and evidence lineage |
| Preserve | What must remain true? | Explicit future constraints bound into Work authority |
| Candidate gallery | Which approach is best? | Equivalent capture protocol and exact candidate selection |

The most defensible feature is not any row alone. It is the complete transition
from seeing a regression to understanding, recovering, and continuing safely.

## Proposed backend contract

### 1. Visual checkpoint manifest

Define a versioned manifest that is independent of any one engine or capture
adapter. Conceptually:

```json
{
  "schema_version": 1,
  "project": {
    "repository": "canonical repository identity",
    "base_commit": "...",
    "tree": "...",
    "candidate_commit": "..."
  },
  "lineage": {
    "work_id": "...",
    "build_id": "...",
    "run_id": "...",
    "engine": "...",
    "session_id": "..."
  },
  "runtime": {
    "adapter": "web",
    "toolchain_digest": "...",
    "environment_digest": "...",
    "fixture_digest": "..."
  },
  "captures": [{
    "target": "mobile-home",
    "route_or_scene": "/",
    "viewport": {"width": 390, "height": 844},
    "image_digest": "sha256:...",
    "structure_digest": "sha256:...",
    "interaction_digest": "sha256:..."
  }],
  "evidence_refs": [],
  "limitations": [],
  "strength": "code-restorable"
}
```

The final schema must use canonical repository identities, stable structured
errors, bounded payloads, and the claim lexicon. The example is direction, not
an approved wire contract.

### 2. Content-addressed artifact storage

Extend the content-addressed artifact approach beyond text trajectories to
binary images, recordings, DOM/accessibility snapshots, patches, manifests,
and optional fixture bundles.

Requirements:

- hash before publication and verify on read;
- deduplicate identical content;
- keep bulk bytes outside the graph while recording durable digest references;
- make missing bytes a visible degraded state;
- support retention, export, backup, and restore;
- exclude secrets and provide explicit capture boundaries for user data;
- keep authoritative decisions and lineage in the graph, not only in a
  deletable artifact index.

### 3. Graph representation without taxonomy growth

Use the existing node and edge vocabulary unless implementation proves it
cannot represent the contract:

- an `Evidence` payload records an observed visual checkpoint manifest;
- the producing `Run`, exact candidate, and relevant verification remain linked
  through existing provenance edges;
- marking a version Known Good is an append-only owner action referencing that
  checkpoint;
- compare results are derived projections unless accepted as durable evidence;
- restore or fork creates a new Mission/Run lineage from the selected state;
- a `Receipt` records the resulting restoration or selection effect;
- corrections supersede claims rather than mutating old evidence.

The UI consumes a read projection optimized for the visual timeline and causal
questions; it should not scan the entire graph synchronously.

### 4. Capture adapters

Create a private adapter interface for launching and observing visual targets:

- prepare or reuse a runtime;
- launch the app and wait for readiness;
- navigate to declared routes/scenes/states;
- perform bounded interactions;
- capture pixels, structure, accessibility, logs, and runtime identity;
- report missing capabilities and capture limitations;
- terminate or retain the runtime according to policy.

The first production adapter should target browser-based projects. Later
adapters cover iOS/iPad simulators, game engines, and design tools. Containers
and VMs improve reproducibility, but the first browser slice can run locally
before portable runtimes are complete.

### 5. Project snapshot and restore service

For a mid-run state, Agent OS must preserve an exact source tree even if the
agent has not made a normal commit. Use a durable internal commit/ref, bundle,
or equivalent content-addressed tree that cannot disappear during Git garbage
collection.

Restore must:

- validate repository and artifact identity;
- create a fresh branch/worktree or equivalent new head;
- never force-reset the user's active checkout;
- preserve the later exploration and its evidence;
- invalidate any approval or review that no longer applies;
- rerun the appropriate build and observation before claiming reproduction;
- record the origin checkpoint and resulting exact head.

Partial recovery should initially be implemented as an agent-assisted, bounded
change against the selected reference—not as a claim that arbitrary visual
regions can be mechanically cherry-picked.

### 6. Causal attribution projection

Build Agent Blame as a query/projection over existing evidence plus capture-time
runtime identities. It should resolve:

```text
selected visual target
  -> captured runtime object/component
  -> source files, assets, and diff hunks
  -> candidate revision and Run
  -> prompts, interventions, and corrective turns
  -> originating Work, decisions, review, and delivery
```

Every returned link carries a basis and confidence class. Model-generated
summaries can explain the chain, but they cannot manufacture or upgrade the
underlying attribution.

### 7. Comparison engine

Support several forms of comparison:

- exact pixel difference for deterministic regions;
- masked or tolerance-aware image difference;
- structural DOM/accessibility/component difference;
- interaction and state-transition difference;
- human annotation and preference;
- model critique clearly labeled as judgment rather than observed fact.

The comparison manifest must record viewport, content/fixture identity,
animation and timing policy, masks, thresholds, and tool versions. Otherwise a
visual score is not reproducible evidence.

### 8. Runtime reproducibility

Code rewind and visual replay are different promises. Runtime fingerprints
should include dependency locks, build tools, operating-system/runtime image,
capture adapter, fixtures, feature flags, fonts, and relevant device settings.
Secrets are referenced by identity or enrollment requirement, never captured
as checkpoint bytes.

Local containers and VMs are valuable here because they let Agent OS retain or
reconstruct warm, isolated project environments. Rented Linux execution can use
the same manifest and adapter contract later.

## Interface direction

### Work, Canvas, Builds, and Library

This direction extends the existing product model rather than creating another
operations surface:

- **Work** holds intent, conversation, annotations, and protected qualities.
- **Canvas** is where the user sees live and saved visual results, compares
  alternatives, and asks why something changed.
- **Builds** show execution progress and produce visual versions.
- **Library** holds accepted visuals, reusable references, and durable project
  knowledge.

The internal term can remain *visual checkpoint*. Product copy should likely
favor *Version*, *Known Good*, *Compare*, *Restore*, *Fork*, and *Why did this
change?* The exact vocabulary remains a design decision.

### Studio and Autopilot

The same engine supports two modes without splitting the product:

**Studio** emphasizes direct manipulation:

- live preview and visual timeline;
- alternatives and side-by-side comparison;
- click or Pencil annotation;
- selection-level questions and Agent Blame;
- rapid steer, fix, preserve, restore, and fork actions.

**Autopilot** emphasizes outcome delegation:

- Agent OS plans, executes, observes, critiques, and corrects;
- meaningful visual boundaries are checkpointed automatically;
- divergence from protected visuals is detected;
- the owner is interrupted only for real judgment;
- every interruption offers a recognizable result and a safe next action.

Studio and Autopilot share Work, versions, provenance, and runtime state. A user
can move between them at any time.

### Timeline interaction

The visual timeline should prioritize large, recognizable previews over commit
metadata. A selected version reveals:

- what visibly changed;
- whether it is Known Good;
- replay/restoration strength;
- the Work intent and concise agent summary;
- verification or limitation status;
- Compare, Restore, Fork, Preserve, and Why actions.

Technical provenance, raw logs, commit identities, and full evidence live one
level deeper. The interface should never turn the main creative workspace into
a graph explorer.

## Phased implementation plan

The phases below form one complete product direction. The first slice is a
learning release, not permission to permanently narrow the product to web apps.

### Phase 0 — Contract and feasibility spike

Goal: prove that one real external web project can be checkpointed, reproduced,
and restored without destructive Git operations.

- Define visual checkpoint manifest v1 and truthful strength levels.
- Generalize content-addressed storage for binary artifacts.
- Capture one desktop and one mobile browser state plus DOM/accessibility data.
- Preserve an exact mid-run tree.
- Restore into a new worktree/head and rerun the capture.
- Measure capture latency, storage, reproducibility, and visual stability.
- Do not build the polished timeline until this contract works.

Exit evidence:

- the restored version survives an Agent OS restart;
- its source identity matches the checkpoint;
- the app relaunches from documented inputs;
- comparison reports its method and limitations;
- no user branch or later history is destroyed.

### Phase 1 — Web Visual Time Machine vertical slice

Goal: deliver the complete see–compare–restore–continue loop for web apps.

- Attach visual versions to Build results.
- Add a visual timeline inside Canvas/Build detail.
- Support explicit save and append-only Known Good designation.
- Implement side-by-side comparison.
- Restore or fork a whole code-restorable version into a new Build.
- Let the next Build carry the selected visual as an explicit reference.
- Handle missing artifacts, failed relaunch, stale fixtures, and storage limits
  visibly.

Exit evidence:

- a user can recognize and recover a prior version without seeing a commit hash;
- restoration completes through the product interface;
- later history remains available;
- a second agent can continue from the restored state with the reference bound
  into its work.

### Phase 2 — Build- and screen-level Agent Blame

Goal: answer “why did this change?” truthfully before attempting perfect
element-level attribution.

- Link routes/screens and captures to the Build/run that first changed them.
- Present the originating Work, agent turns, candidate diff, corrections,
  review, and delivery chain.
- Add exact/associated/candidate/unknown attribution labels.
- Provide Compare, Restore, Fork, Fix forward, and Preserve actions from the
  explanation.
- Benchmark projection latency so the answer feels immediate.

### Phase 3 — Element-level web attribution and visual protections

Goal: connect a selected rendered element to reliable component/source lineage.

- Capture stable DOM, accessibility, component-owner, CSS, and source-map
  identities.
- Resolve selected elements to relevant diff hunks and causal Builds.
- Let users convert selected qualities into explicit future constraints.
- Detect substantial divergence from Known Good references.
- Require a human or declared policy decision before automatic rollback based
  only on visual judgment.

### Phase 4 — Multi-candidate visual exploration

Goal: make multi-model execution visibly better than a single-agent loop.

- Run materially different candidate directions in isolated runtimes.
- Normalize routes, fixtures, viewports, and capture protocol.
- Present a visual candidate gallery with observed evidence and labeled model
  critique.
- Allow selection, combination through a new bounded Build, or continuation of
  multiple branches.
- Record exact selection lineage and evaluate whether parallel candidates
  improve accepted outcomes enough to justify their cost.

This is the visual product interpretation of historical `AOSV1-083`, not merely
an operational candidate table.

### Phase 5 — Native, game, and design-tool adapters

Goal: extend the same product contract without forking the user model.

- iPhone/iPad simulator capture, accessibility identity, interaction replay,
  and screen-level attribution.
- Physical-device proof only where release or device-specific behavior requires
  it.
- Game scene/entity/asset adapters and deterministic scene setup.
- Design-tool page/layer/component/operation adapters.
- Platform-specific replay limitations shown through the same checkpoint
  strength vocabulary.

### Phase 6 — Proactive autonomous recovery

Goal: let Agent OS safely protect quality during long unattended work.

- Checkpoint before high-uncertainty changes.
- Compare results against protected visuals and behaviors.
- Self-correct within the approved Work when evidence is strong.
- Preserve competing results when judgment is required.
- Recommend rewind, fork, or fix-forward with consequences.
- Learn routing and checkpoint policies from measured outcomes without silently
  weakening owner constraints.

## Relationship to existing Agent OS work

### Existing substrate to reuse

| Existing capability | Role in this direction |
| --- | --- |
| Append-only artifact graph | Causal lineage, corrections, selections, and restoration receipts |
| Exact approval and delivery identity | Bind versions and selected candidates to exact source state |
| Work revision undo | Pattern for non-destructive user-facing restoration |
| Work / Canvas / Builds / Library | Product objects and surfaces for the experience |
| Worktrees and candidate commits | Isolated preview, fork, and new-head restoration |
| Prompt registry and flight recorder | Agent-turn provenance and trajectory references |
| Verification and independent review | Separate observed facts from agent assertions |
| Browser/simulator proof tools | Early capture-adapter implementation evidence |
| Local container/VM and remote-runtime plans | Reproducible, portable visual runtimes |

### Historical backlog items to reshape

- **`AOSV1-081` — request-evidence and checkpoint controls:** retain the
  deterministic observed checkpoint requirement; elevate rendered project
  state and restoration strength into the core product contract.
- **`AOSV1-082` — fork, executor change, and reviewer escalation:** retain
  separate run identity and evidence; make visual-version forking and recovery
  the primary user outcome.
- **`AOSV1-083` — candidate-run comparison and selection:** retain exact-head
  selection and observed evidence; redesign it as a visual candidate gallery
  and comparison workflow.
- **Durable goal-thread branching:** useful for preserving alternate intent,
  but should join visual branches rather than create a separate conversation
  tree product.
- **Portable evidence and complete restore:** prerequisites for stronger claims
  and cross-machine replay, but they should serve this visible recovery loop.

### What should not distract from this direction

- A generalized bring-your-own-agent gateway.
- Agent-to-agent messaging protocols.
- More model/provider buttons without measured routing value.
- Graph visualizations as the primary consumer interface.
- Autonomous backlog-generation machinery.
- Perfect cross-platform element attribution before the web loop proves value.
- Cloud execution before the local runtime and checkpoint contract works.

## Risks and guardrails

### False confidence in restoration

A commit does not capture external APIs, migrations, databases, fonts, package
registries, or mutable fixtures. Every checkpoint must expose what is and is not
restorable. A failed replay degrades the checkpoint honestly; it does not erase
the saved visual or fabricate success.

### False causal attribution

Visual output often results from many files, inherited styles, generated code,
runtime data, and several agent turns. Agent Blame must show evidence basis and
uncertainty. A model explanation is never the source of truth for causality.

### Private or sensitive captures

Screenshots, databases, DOM text, recordings, and logs can contain customer or
secret data. Capture policy needs scope controls, redaction, encryption and
retention decisions, export/delete behavior for bulk artifacts, and visible
degraded states when capture is intentionally disabled.

### Storage and performance

Naive video, simulator, dependency, and VM snapshots can grow without bound.
Use content addressing, incremental snapshots, deduplication, accepted-version
retention, intermediate expiry, and storage budgets. The visible timeline must
load from incremental projections rather than full provenance traversal.

### Visual metrics becoming the goal

Pixel similarity is useful evidence, not design quality. It must not suppress
intentional iteration, responsive behavior, accessibility improvements, or
creative divergence. The owner controls which qualities are protected.

### Interface complexity

The backend can expose enormous detail. The main product must remain calm:
recognize the version, understand the consequence, and take the next action.
Raw graph and engine details stay behind progressive disclosure.

## Success measures

Measure the user outcome rather than checkpoint volume.

Primary signals:

- median time from noticing a regression to a runnable recovered version;
- percentage of attempted code-restorable checkpoints successfully restored;
- percentage of runtime-replayable checkpoints successfully reproduced after
  service restart and, later, on another compatible host;
- percentage of Agent Blame answers with exact or strongly associated evidence;
- visual regressions detected before owner acceptance;
- autonomous Build iterations completed without losing an accepted visual;
- user-reported confidence allowing Agent OS to continue unattended;
- accepted outcomes per wall-clock minute and per novel model token.

Guardrails:

- no destructive checkout reset or loss of later history;
- no secret-bearing artifacts captured outside policy;
- checkpoint overhead remains bounded and does not make the creative loop feel
  slow;
- false attribution and false replay claims are tracked as product defects;
- accessibility and behavioral correctness do not regress while optimizing
  visual similarity;
- storage use and retention consequences remain visible.

The first keep/iterate decision should follow repeated use on at least one real
external visual project, not Agent OS improving its own interface alone.

## Recommended priority

This should become a top-level product program after the minimum runtime and
recovery kernel is dependable. It should not wait for a generalized cloud
platform, team gateway, or every current backlog item.

Recommended sequence:

```text
reliable local execution and truthful recovery
  -> visual checkpoint contract and web feasibility proof
  -> polished Visual Time Machine vertical slice
  -> Build/screen Agent Blame
  -> element-level attribution and protected visuals
  -> multi-model candidate gallery
  -> native/game/design-tool adapters
  -> proactive autonomous visual recovery
```

The product promise to preserve throughout implementation is:

> Agent OS does not merely generate code. It repeatedly observes and improves
> the actual product, remembers every meaningful visual state, explains how it
> got there, and lets the user recover instantly when an agent loses the plot.
