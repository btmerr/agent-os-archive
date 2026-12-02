# Agent OS backlog and commercial-backend review

**Status:** Retired point-in-time assessment; superseded by the current commercial and Fly plans

This document remains useful as historical reasoning. It is not backlog or
implementation authority.

**Date:** 2026-07-31
**Purpose:** Independent-review handoff for Claude. This is a product and
architecture assessment, not authority to queue, plan, implement, retire, or
reprioritize work.

## Executive view

Agent OS is already technically meaningful. Its coherent backend thesis is
stronger than “run several coding agents”:

- one approval digest binds the intended change and exact base;
- the harness enforces bounded execution;
- guarded paths receive observed verification and independent review;
- append-only artifacts preserve causal provenance;
- delivery is bound to the exact candidate head.

Completing the entire backlog is not a useful product milestone. The backlog
contains release-critical defects, stale or overlapping scopes, deferred
research, product experiments, interface work, and machinery for improving
Agent OS itself. Finishing all of it could produce a more elaborate internal
system without demonstrating a market.

The central commercial question is not “is the backlog done?” It is whether
another person or team can connect a real repository quickly, delegate more
work than they safely could before, receive an accepted result faster, and see
credible evidence when Agent OS permits or blocks a change.

My current recommendation is to shape Agent OS around this promise:

> Agent OS is the independent change-authority layer that lets teams safely
> increase how much work they delegate to any coding agent.

That direction is consistent with `docs/POSITIONING.md`, but its value and
initial customer remain unproven. Brian's extensive dogfood use is direct
owner evidence, not evidence of general demand.

## Evidence snapshot

The Agent API was unavailable during the review, so backlog state was read
directly from the append-only SQLite graph in read-only mode.

- 44 actionable queued Idea heads as of `2026-07-30T17:49:36Z`.
- 371 raw Idea nodes still carry `status=queued`; supersession and planning
  edges reduce that history to the 44 actionable heads.
- Current scoreboard snapshot: 362 canonical missions, 143 graph-confirmed
  merges, 96.7% unattended rate, 3.0% mission-failure rate, and 10.7%
  infrastructure-failure rate.
- The scoreboard required approximately 14.4 seconds to compute.
- Codex recorded 395 runs, of which 183 were fix runs: a 46.3% fix-run rate.
- Binding reviewers blocked roughly 60% of recorded Codex review attempts.

These figures show that Agent OS can deliver real work with high unattended
completion. They also suggest too much late defect discovery, repeated work,
and synchronous history processing. They do not establish onboarding quality,
customer value, willingness to switch, or willingness to pay.

## Commercial differentiation

Multi-agent dispatch, cloud workers, sandboxing, hooks, skills, model routing,
audit logs, and enterprise controls are becoming expected capabilities:

- GitHub Copilot agents support pre/post-tool hooks, policy decisions,
  restricted cloud networking, and organization-level customization.
- Cursor offers asynchronous agents on isolated Ubuntu machines.
- Codex runs parallel cloud tasks with enterprise controls.
- Factory markets model-agnostic local, cloud, hybrid, and air-gapped runtimes,
  hierarchical policy, OTEL observability, Missions, and agent readiness.

Relevant primary sources:

- <https://docs.github.com/en/copilot/concepts/agents/hooks>
- <https://docs.github.com/en/copilot/how-tos/copilot-on-github/customize-copilot/customize-cloud-agent/customize-the-agent-firewall>
- <https://docs.cursor.com/background-agent>
- <https://help.openai.com/en/articles/11390924>
- <https://docs.factory.ai/enterprise>

Agent OS should therefore not compete on the number of agents, providers,
workers, dashboards, or policy switches. Its defensible combination is:

1. Exact change authority rather than generic permission prompts.
2. A truthful distinction between agent assertions and independently observed
   evidence.
3. Cross-provider review where policy requires it.
4. Exact-head delivery and portable proof.
5. Evidence-based increases in autonomy under an owner-defined ceiling.

The likely initial customer is a technical founder or a 5–50-person product
team already using multiple coding agents and experiencing review overload.
That bridges the creator-facing Work / Builds / Library experience and the
backend's strongest willingness-to-pay proposition. Choosing this customer is
a strategic owner decision, not a conclusion established by current evidence.

## Candidate bring-your-own-agent gateway

The most commercially useful missing capability may be a GitHub-native gateway
that governs work from agents Agent OS did not launch. It should be a
change-control gateway, not a second generic agent protocol.

### Adoption modes

1. **Observe:** import agent PRs and report policy/evidence gaps without
   blocking.
2. **Draft gate:** external agents may deliver draft PRs, but Agent OS does not
   permit merge.
3. **Protected gate:** an Agent OS GitHub Check is required by branch
   protection.
4. **Managed execution:** Agent OS also supplies the isolated runtime and can
   make its strongest containment claims.

### Truthful integration levels

| Level | How work enters | Honest claim |
|---|---|---|
| Managed | Agent runs inside an Agent OS runtime | Containment, observed lifecycle, resource bounds, cancellation, and complete receipts |
| Instrumented | External agent uses an Agent OS wrapper or hook | Only the events and boundaries the adapter can prove |
| Imported | Existing agent independently opens a PR | No execution-containment claim; Agent OS evaluates the resulting exact commit |

An external agent first registers or is associated with an approved change
envelope: goal, exact base, writable paths, required checks, network posture,
and delivery consequence. When a branch or PR arrives, the GitHub App resolves
the exact head and runs independent checks in a clean Agent OS runtime:

- candidate identity and base relationship;
- actual versus authorized paths;
- protected-path and policy rules;
- required verification on the exact candidate;
- independent review when required by lane policy;
- evidence, approval, and delivery-head agreement.

Agent-reported logs remain assertions. Only observations made by a trusted
Agent OS runtime can satisfy binding evidence requirements. A single GitHub
Check reports allow/block status, exact identities, satisfied claims, missing
claims, and actionable blockers. Any new head invalidates the old result.

A successful check exports a signed portable bundle connecting:

```text
intent -> authority -> agent/run -> candidate -> verification -> review -> delivery
```

This creates a low-switching-cost path: customers can adopt Agent OS around
their existing Codex, Claude Code, Cursor, or Copilot workflow before deciding
whether to use Agent OS-managed execution.

Existing ingredients include the GitHub App foundation, the Mission approval
model, exact-head delivery, remote/container planning, and the Ideas below.
There is no current actionable Idea that defines this gateway as one coherent
product contract.

## Backlog items most dangerous to leave undone

### 1. Authenticated actor identity — `01KY837ZSZWJJQXKZS2RH76V7H`

The shared agent bearer token authenticates possession while request bodies can
select their apparent actor. That is inadequate for team approvals, gateway
integrations, or commercially credible audit records. Principal identity,
scope, expiry, rotation, and provenance binding are prerequisites for
multi-user or external-agent adoption.

### 2. Atomic policy authority — `01KY83809SEQ2ARGJZ8WMQMD2S`

Effective policy and graph provenance can diverge. A binding gateway cannot
make allow/block decisions from configuration whose persistence and authority
record are not atomic. This should be fixed before expanding the policy model.

### 3. Verification process containment — `01KY837XCWS6AHST5ZJ62YQ2G7`

Repository verification executes untrusted code. Complete descendant death,
bounded output, CPU/memory/PID limits, and truthful timeout/cancellation
receipts are a security boundary, not operational polish.

### 4. Rebuildable workflow projections — `01KY8380271RGZMX4C2SZ68B5Q`

Mutable workflow/read tables should be deterministic projections of append-only
authority. This becomes load-bearing after crashes, restore, cloud migration,
and additional workers.

### 5. Truthful complete recovery — `01KY837ZHJNQJRN5YCC11B04DP`

Current graph backups can survive while referenced evidence, configuration,
operational registrations, or secrets enrollment do not. Cloud hosting without
a proved recovery set would improve availability theater more than actual
recoverability.

### 6. Remote containment and lifecycle

- Containment parity: `01KYS715Y3GXC1VBP7H9DH1342`
- Remote lifecycle/reclamation: `01KYSYWM818XRKBMAM5WXBNGES`

These are already in planning rather than the actionable queue. Remote dispatch
is correctly disabled until fail-closed containment lands. They are necessary
for the proposed local-container -> local-VM -> rented-Linux progression.

## Backlog items that should be reshaped before implementation

### 1. Recurring deslop-Idea emitter — `01KYT2AQHF4HA1TPCX54NVWRNF`

Recommendation: retire or reject.

This creates an automated mechanism for generating internal work from a proxy
metric. It risks backlog pollution, permanent self-maintenance, and optimizing
Agent OS for slopcheck rather than accepted customer outcomes. Hotspot analysis
is useful when a human or concrete defect calls for it; a recurring Idea
factory is not.

### 2. Per-mission slop scoreboard — `01KYT2AQ5W1EPV70R2NTF4S9NA`

Recommendation: narrow to diagnostic evidence or defer.

Syntactic erosion can support review, but engine rankings and routine mission
telemetry invite proxy gaming and add critical-path work. Slop should not become
a commercial product KPI.

### 3. Earned Autonomy Authority Envelope — `01KY877Y8TEKTJFQ4H5QZ71XBG`

Recommendation: keep the direction, radically narrow the first slice.

The current text spans readable/writable data, network destinations, packages,
credentials, acting identity, external mutation, spend, data flows, and
irreversibility. Begin with one enforceable commercial boundary—filesystem and
network destinations—then add dimensions only when a real integration requires
them. Do not create a giant advisory schema.

### 4. Multiple high-risk review lenses — `01KY874AZ88W37WTZAK33YC0PQ`

Recommendation: make reviewer calibration a prerequisite.

Review is already a late, high-block-rate stage. Additional lenses may improve
coverage, but they may also multiply latency and invented blockers. The
reviewer-calibration set `01KY8749RYTPXTAW03YQ9J9Z0S` should first establish
precision, recall, severity calibration, and which risk-specific lens changes
accepted outcomes.

### 5. Product-planning gate — `01KY8STMTVYP45HG1JMZBZ8MW3`

Recommendation: retain only if the proportional bypass is mechanically clear.

Consequential product choices need a decision frame. Known defects, accepted
parity, implementation details, and routine maintenance should pay none of that
cost. Measure prevented plan corrections per owner minute, not completed
planning forms.

### 6. Pi executor — `01KY8745GX129WWFAVAF40CGEV`

Recommendation: defer behind the gateway and external pilot.

Another managed engine adapter expands the provider matrix but does little for
distribution. A provider-neutral imported/instrumented gateway would test the
larger commercial claim first.

## Work to defer until external evidence earns it

- Architecture Half-life: `01KY877ZJ1NJMH6FMK91KJ5MG5`
- Context Bill and lazy loading: `01KY877X7HYFT09MWVB8QHK85F`
- Repository Orientation Map: `01KY874BJ5YCEKWYXFN2H7MQG7`
- Skill optimization tranche: `01KY8SNKYECX66123CAXPAF541`
- Creator Completion Packs: `01KY6JB4RGG3GNJ4QH1JWQKAKX`
- Audience Lenses: `01KY6VPG7HYNN163DCB0RJ5WY5`
- Pi bridge: `01KY87463K136TN6SPKNFTJJRQ`

These may become useful. The present evidence does not show that they are the
constraint preventing another user from reaching an accepted outcome.

## Work that should move earlier

### 2. External creator/team pilot — `01KY6JBF2W7A6YWR7MD2N84PKQ`

The pilot should observe setup, first value, repeat use, switching behavior,
owner effort, evidence comprehension, recovery, and whether participants choose
to keep using Agent OS. Stated enthusiasm is not enough.

### 3. Accepted-outcome and director-effort measurement — `01KY6JA4ES9M6WV5JRVJETN5Z3`

Optimize for time and owner effort per accepted outcome rather than missions,
tokens, review volume, or agent utilization.

### 4. Reviewer calibration — `01KY8749RYTPXTAW03YQ9J9Z0S`

This is necessary before adding more binding or parallel review machinery.

### 5. Intent Trace — `01KY877YT2SJYJG0RCATYE5S1M`

This directly strengthens the differentiated promise if it remains a bounded,
derived read product: show whether each accepted criterion survived planning,
execution, verification, and delivery without inventing missing links.

## Backend performance direction

Agent OS should optimize time-to-accepted-outcome as a first-class measure.
Two backend changes appear higher-leverage than a database migration.

### Reusable stage receipts

Represent expensive pipeline stages as a durable DAG:

```text
prepare -> execute -> inspect -> verify -> review -> deliver -> deploy
```

Each receipt binds the candidate tree, environment/runtime image, policy,
command, and tool version. A delivery failure should not invalidate execution;
a localized fix should invalidate only affected checks; mechanically
equivalent base movement should preserve candidate evidence.

Combine this with warm repositories, dependency caches keyed by lockfiles,
environment preparation before approval without write authority, early cheap
contract checks, and parallel independent checks where dependencies allow.

### Incremental read projections

Keep the append-only graph as authority, but stop serving interactive views by
rescanning full history. Deterministic materializers should incrementally
maintain mission attention, engine health/capacity, scoreboard, routing,
evidence summaries, and Work / Builds / Library projections. Every projection
must remain rebuildable and comparable with a clean reconstruction.

Suggested targets:

- common API reads below 250 ms;
- scoreboard below 500 ms from materialized state;
- readiness below 50 ms;
- expensive audits explicitly asynchronous.

Do not migrate to Postgres merely to appear commercial. First remove repeated
computation and prove the workload that SQLite cannot serve.

## Suggested sequencing hypothesis

This is a hypothesis for review, not an approved roadmap:

1. Prune stale, duplicate, self-generating, and already-satisfied backlog heads.
2. Finish the small authority/recovery kernel: identity, atomic policy,
   verification lifecycle, rebuildable projections, and complete restore.
3. Finish local OCI, local VM, and fail-closed remote execution using one
   RuntimeProvider contract.
4. Make the critical path reusable and interactive projections incremental.
6. Run the external pilot before broad platform or enterprise expansion.
7. If external users show multi-agent governance pain, build the gateway first
   in observe/imported mode.
8. Add protected enforcement and signed portable proof only after the
   observe-mode evidence confirms the job.
9. Expand earned autonomy and team controls from measured demand.

## Questions for Claude

Please inspect repository truth and the live graph rather than accepting this
memo uncritically. Analysis only: do not mutate files, queue Ideas, or launch
missions unless Brian separately asks.

1. Is the bring-your-own-agent gateway consistent with Agent OS's canonical
   positioning, or does it dilute the deliberate “lead deep” harness strategy?
2. What is the smallest coherent gateway slice that tests demand without
   creating a generic integration framework?
3. Which “dangerous to leave undone” priorities are wrong, already satisfied,
   or sequenced incorrectly in current code?
4. Which actionable Idea heads are stale duplicates or describe defects that
   implementation has already changed?
5. Which queued Ideas should be retired, reshaped, or explicitly held behind
   the external-pilot evidence gate?
6. Is reusable stage evidence the correct way to reduce the fix/review critical
   path, or is there a smaller architectural correction?
7. Would incremental materialized projections preserve the graph's authority
   cleanly, and which projection should be the first measured slice?
8. Does path-scoped guarded mode put the independent-review differentiator on
   the right commercial boundaries, or are important consequence classes still
   uncovered?
9. What evidence would distinguish a real willingness-to-pay problem from an
   elegant internal control-plane thesis?
10. If only five backlog outcomes could ship before the external pilot, which
    five should they be and why?

## Requested Claude output

Return:

1. strongest agreements and disagreements, tied to current code/graph evidence;
2. a `keep / reshape / defer / retire` table for the referenced Ideas;
3. missing commercial or backend risks;
4. a ranked five-outcome pre-pilot recommendation;
5. explicit assumptions and the cheapest evidence that could falsify them.
