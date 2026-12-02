# Experience contract

## Contract

| Field | Decision |
| --- | --- |
| Affected person | A creator who lets one or more coding agents build a visual product and notices that a later result is worse than a version they trusted. |
| Trigger | A visual regression, uncertain redesign, autonomous divergence from a protected quality, or desire to understand why a result changed. |
| Context | The creator is already in Work, Canvas, or a Build result. They recognize screens and interactions more readily than commits or agent sessions. |
| Job | Find the last good result, understand the meaningful change, choose a safe recovery path, and keep building without losing later work. |
| Current behavior | Inspect screenshots, chat history, Git history, diffs, and agent logs; guess a commit; manually branch or reset; then try to reproduce the old runtime. |
| Desired progress | Reach a runnable recovered or forked visual direction in minutes, with current work preserved and future agents bound to the intended reference. |
| Product promise | Agent OS remembers meaningful visual states, explains its evidence for how they changed, and creates a safe new lineage from any restorable state. |
| Durable source of truth | Work intent and constraints, Build lineage, exact project identity, visual checkpoint manifests, owner decisions, evidence, and restoration receipts in the append-only artifact graph plus content-addressed bytes. |
| Accountable owner | Brian for product direction; the future implementing mission owns measured feasibility and truthful capability labels. |

## Journey boundary

### Entry

The person enters from one of four stable homes:

- a selected Canvas result and its visual history;
- a Build that is **Ready to review**, **Finished**, **Needs you**, or **Couldn't
  finish**;
- a Known Good visual in Library;
- a drift interruption that deep-links to the exact comparison.

No notification or list row becomes a competing source of truth. It returns to
the same Version, selection, comparison, and Work context.

### Interruption

Only material drift that requires owner judgment interrupts. The compact
contract is:

> **This build changed a protected visual**
>
> The mobile navigation no longer matches your Known Good version. Both
> versions are preserved.
>
> **Compare with Known Good** · **Keep building**

The interruption binds to the exact Build, current Version, Known Good Version,
and protected quality. It expires when the Build or decision is superseded.
Dismissal removes the interruption, not the durable **Needs you** state.

### Recovery and resume

The person can:

- restore the whole source state as a new Build;
- fork a direction without changing the current result;
- ask for a bounded fix forward using the Version as evidence;
- protect one quality for future Work;
- leave without acting and return to the same comparison.

A restore acknowledgement, pending reproduction, completed restore, failed
replay, and cancelled restore are distinct states. The current Version becomes
the new head only after the new Build reaches the declared completion boundary;
the prior head and all later history stay available.

### Administration and support

Storage, retention, capture privacy, unavailable adapters, stale credentials,
and replay prerequisites live in Settings and Version details. They are not
inserted into the main comparison unless they change the present decision.
Exported evidence retains version, project, viewport, fixture, method, and
limitation metadata.

### Exit

The person exits with one durable outcome:

- current Version retained;
- a restored Build created;
- a new direction forked;
- a fix-forward Build requested;
- a protected quality recorded;
- or no change, with comparison context saved for later.

## Central objects and relationships

```mermaid
flowchart LR
  Work["Work\nintent + constraints"] --> Build["Build\nexecution + result"]
  Build --> Version["Version\nvisual + source identity"]
  Version --> Capture["Captures\nroutes, viewports, structure"]
  Version --> Evidence["Evidence\nchecks, review, limitations"]
  Version --> Compare["Comparison\nderived view"]
  Version --> Attribution["Attribution\ncausal read projection"]
  Version --> KnownGood["Known Good\nowner designation"]
  KnownGood --> Protection["Protected quality\nfuture Work constraint"]
  Version --> Recovery["Restore / fork / fix forward"]
  Recovery --> NewBuild["New Build\nappend-only lineage"]
  NewBuild --> NewVersion["New current Version"]
```

### Object rules

| Object | Ownership and lifecycle |
| --- | --- |
| Work | The user-authored goal and explicit constraints. Revisions are append-only. |
| Build | A bounded attempt to satisfy Work. It uses the existing six consumer states. |
| Version | A Build result bound to exact source and one or more visual captures. It may be intermediate, current, Known Good, restored, stale, or degraded. |
| Capture | One route/scene, viewport/device, appearance, fixture, image, and optional structure/interaction observation. |
| Known Good | An owner designation referencing one immutable Version. A later owner action may supersede it; history remains. |
| Comparison | A temporary or saved projection over two exact Versions and one declared method. It never mutates either side. |
| Attribution | A read projection from selected visual target to supported causal evidence. Confidence is derived from evidence, not narration. |
| Protected quality | Explicit Work constraint derived from selected visual evidence. It can be revised or retired through a new Work revision. |
| Restoration receipt | Records selected Version, new Build/head, actor, consequence, replay result, and lineage. |

## Sequence of attention

### 1. Orient

**Primary question:** Is the result I am looking at current, trusted, or an
older version?

**Primary action:** Select a recognizable Version.

**Now:** large preview, current/Known Good identity, relative time, visible
change summary, Build state.

**Next:** compare target and action.

**Later:** commit, engine, session, toolchain, evidence digest.

**Never:** raw graph IDs, token counts, agent narration, full logs.

### 2. Scan or triage

**Primary question:** Which Version is the reference I meant to preserve?

**Primary action:** **Compare with current**.

**Now:** version thumbnails, Known Good marker, current marker, missing/degraded
preview state, one-line visible change.

**Next:** comparison mode and selected quality.

**Later:** capture strength, route/device inventory, retention.

**Never:** a badge for every internal stage or model.

### 3. Focus or compare

**Primary question:** What materially changed between these exact Versions?

**Primary action:** **Restore this version** or **Keep current**, depending on
which side is selected.

**Now:** both exact labels, matched route/viewport, side-by-side preview,
selected difference, consequence of acting.

**Next:** restore/fork/fix-forward choice and confirmation.

**Later:** Overlay, Changes, structural diff, annotations, technical evidence.

**Never:** an unqualified percentage presented as design quality.

### 4. Understand cause

**Primary question:** Why did this selected screen, element, or behavior change?

**Primary action:** **Compare before and after**.

**Now:** selected target, attribution level and basis, first affected Version,
originating Work, concise causal chain.

**Next:** fix, restore, fork, or protect the quality.

**Later:** prompt references, full diff, review transcript, raw source mapping.

**Never:** hidden chain-of-thought or a fabricated single author.

### 5. Commit

**Primary question:** What exact state will be created, and what stays safe?

**Primary action:** **Restore as new build**, **Fork a direction**, or
**Fix forward from this version**—one per selected path.

**Now:** target Version, scope, new lineage, current history preserved, replay
claim and known limitation.

**Next:** accepted request and pending Build.

**Later:** generated branch/worktree identity.

**Never:** a generic **Confirm**, **Continue**, or **OK**.

### 6. Observe

**Primary question:** Was the requested recovery accepted, reproduced, and made
current?

**Primary action:** **Open restored build** while pending or complete.

**Now:** accepted/pending/completed state, current step in user language,
preserved source Version, truthful replay status.

**Next:** inspect result and resume Work.

**Later:** logs and adapter diagnostics.

**Never:** claim **Restored** when only queued.

### 7. Recover or resume

**Primary question:** What failed, what remains available, and what can I do
now?

**Primary action:** **Retry reproduction** when safe; otherwise
**Use code-restored version** or **Return to comparison**.

**Now:** failure, consequence, preserved artifacts, strongest remaining
capability, next safe action.

**Next:** prerequisites or revised Work.

**Later:** technical diagnostics.

**Never:** erase the Version because replay failed.

## Action vocabulary

| Moment | Primary label | Immediate effect |
| --- | --- | --- |
| Visual history | **Compare with current** | Opens a comparison bound to the selected and current Versions |
| Save trust | **Mark Known Good** | Appends an owner designation; does not freeze or mutate the Version |
| Compare | **Restore this version** | Opens a focused consequence confirmation |
| Restore confirmation | **Restore as new build** | Creates a new Build/head from the selected source state |
| Alternate path | **Fork a direction** | Creates an independent Build lineage and preserves the current head |
| Improve current | **Fix forward from this version** | Creates Work that binds the selected visual as a reference |
| Attribution | **Compare before and after** | Opens exact affected Versions and matched capture target |
| Future constraint | **Protect this quality** | Creates an editable Work constraint with evidence reference |
| Drift interruption | **Compare with Known Good** | Opens the exact current/known-good comparison |
| Drift alternative | **Keep building** | Records the decision to accept the divergence for this Build |
| Failed replay | **Retry reproduction** | Reattempts only the failed reproduction step against the same exact Version |

## Required states

| State | Required treatment |
| --- | --- |
| Loading | Preserve timeline geometry and selected identity; preview skeleton has an accessible loading label. |
| Empty | “No visual versions yet.” Explain that the first runnable Build creates one; do not show disabled recovery controls. |
| Selected | Visible border, text state, and accessibility selection; never color alone. |
| Current | Exactly one Version per active lineage; label **Current**. |
| Known Good | Owner-designated and durable; label **Known Good** with designation time in details. |
| Restore accepted | Receipt exists; **Restoration requested** is distinct from reproduction. |
| Restore pending | New Build is **Building**; selected source and current head remain visible. |
| Restore complete | New Version is current; lineage reads “Restored from Version 12.” |
| Restore failed | State what failed, what remains code-restorable, and offer bounded recovery. |
| Missing artifact | Keep metadata and lineage; say which preview or runtime bytes are missing. |
| Stale comparison | One side changed or was superseded; refresh against the exact current Version before acting. |
| Permission blocked | Explain who can restore/fork or change capture policy; comparison remains available. |
| Offline | Preserve local selection and annotations; defer consequential action until exact state can be rebound. |
| Unknown attribution | Say “Agent OS cannot link this selection to a specific change yet”; show supported Build/screen evidence. |
| Concurrent change | Pin comparison to exact Versions; offer **Compare with latest** without discarding current context. |
| Large history | Virtualize and group by meaningful Build boundary; Known Good and current remain reachable. |
| Privacy redaction | Show that capture was intentionally limited and which attribution/replay claims are unavailable. |

## Major element defense

| Element | Need and authority | Absence test |
| --- | --- | --- |
| Large visual preview | Recognition is the core advantage over Git history; existing Canvas authority is visual-first. | Without it, the person must recall commit/time metadata and the feature collapses into Git history. |
| Version timeline | Makes meaningful states browsable while retaining Canvas context. | Without it, recovery requires leaving the product and reconstructing history. |
| Current/Known Good labels | Prevents restoring or protecting the wrong state. | Without explicit labels, thumbnails are ambiguous and consequential actions are unsafe. |
| One-line visible change | Helps triage without forcing diff inspection. | Without it, every thumbnail requires manual visual comparison. |
| Comparison identity bar | Binds both exact Versions, route, and viewport. | Without it, visual differences can be attributed to mismatched context. |
| Restore consequence block | Names new lineage and preservation before commitment. | Without it, **Restore** sounds destructive or falsely instantaneous. |
| Attribution confidence and basis | Keeps causal claims truthful. | Without it, an explanation reads as certainty and damages trust. |
| Causal steps | Shows shared responsibility across intent, Build, correction, and review. | Without it, the last model appears to be the sole author. |
| Protected quality | Converts recognition into future authority. | Without it, the user must repeat the same preference in every agent conversation. |
| Technical details disclosure | Supports audit and debugging without polluting the creative surface. | Without it, experts cannot validate identity or evidence; placing it earlier overwhelms the main job. |

## Accessibility and input

- Timeline cards are a named list of Versions with selected/current/Known Good
  states exposed separately.
- Keyboard and switch users can move Version-by-Version, open details, and
  invoke the same actions without relying on hover or drag.
- Compare modes have text labels and state; difference meaning is not encoded
  only in red/green overlays.
- Side-by-side panes preserve logical reading order and provide independent
  zoom/pan descriptions when synchronized.
- The selected visual target receives a persistent outline and an accessible
  name derived from route/component/accessibility identity—not screen
  coordinates alone.
- Causal steps form an ordered list; their connector line is decorative.
- Reduced motion disables scrub interpolation and animated overlay flicker.
- Touch targets meet the current 44-point contract on compact web and Apple
  surfaces.
- iPad Pencil annotation supplements, but never replaces, touch, keyboard, or
  accessibility actions.
- Restore confirmation announces target, scope, preservation, and pending
  status. Completion is a durable status message, not a toast alone.

## Assumptions, learning plan, and guardrails

### Assumptions

- People recognize a trusted visual more reliably than a commit.
- Side-by-side comparison is the clearest first mode.
- Whole-Version restoration delivers value before arbitrary region recovery.
- Screen/Build attribution is useful before element-level attribution.
- A material protected-quality divergence is worthy of interruption.

### Riskiest questions to test

1. Can a person find the intended Version from six to twelve realistic
   thumbnails without opening Git history?
2. Do they understand that restore creates a new Build and preserves the
   current direction?
3. Does **Known Good** feel like an intentional reference rather than a locked
   release?
4. Do attribution labels calibrate trust, or do users read every explanation as
   exact?
5. Which qualities are worth protecting, and can people express them without
   writing brittle pixel rules?

### Guardrails

- No destructive branch reset.
- No restoration or visual-reproduction claim without matching evidence.
- No model attribution without a stated basis.
- No automatic rollback based only on a visual score.
- No secret-bearing capture outside declared policy.
- No new top-level consumer navigation item.
- No raw operational vocabulary in the main journey.

### Success signal

On a real external browser project, a person notices a regression, finds the
right prior Version, understands the restore consequence, creates a runnable
restored Build, and resumes Work in under five minutes without inspecting a
commit hash or losing later history.

## Deterministic experience gate

| # | Result | Evidence |
| --- | --- | --- |
| 1 | Pass | The contract names the creator, visual-regression trigger, current Git/chat workaround, recovery job, and desired runnable outcome. |
| 2 | Pass | Each attention moment above has one primary question and one primary action; alternate paths appear only after path selection. |
| 3 | Pass | Every information group in the attention sequence is classified now, next, later, or never. |
| 4 | Pass | Raw graph IDs, agent narration, token metrics, unqualified scores, and redundant internal states are explicitly excluded. |
| 5 | Pass | Compare, Restore as new build, Fork a direction, Fix forward, Protect this quality, and Retry reproduction predict their effects. |
| 6 | Pass | The major-element table ties every proposed group to user need, current product authority, and an absence test. |
| 7 | Pass | Request acknowledgement, Building/pending, reproduction completion, failure, and recovery have distinct copy and state. |
| 8 | Pass | Loading, empty, permission, stale, offline, error, success, missing-artifact, concurrent, and recovery states are defined. |
| 9 | Pass | Exact Versions pin comparison; selection, annotations, scope, and useful return position survive navigation and recoverable failure. |
| 10 | Pass | Assumptions, prototype questions, guardrails, measurable success, and accountable owner are explicit. |

Passing this gate authorizes visual design. It is not usability evidence and it
does not authorize backend implementation.

## Notification gate: protected visual divergence

| # | Result | Evidence |
| --- | --- | --- |
| 1 | Pass | Only the owner of the protected quality is interrupted, and only when material divergence needs judgment. |
| 2 | Pass | Routine progress remains in Builds; low-confidence or non-material drift stays in the durable timeline. |
| 3 | Pass | Title names the changed protected visual; body names the consequence and preserved versions. |
| 4 | Pass | Copy uses Work/Build/Version language and omits engine, lifecycle, graph, and sensitive capture details. |
| 5 | Pass | **Compare with Known Good** and **Keep building** predict their effects. |
| 6 | Pass | Safe **Keep building** can complete directly; comparison opens because visual judgment needs full context. |
| 7 | Pass | Both actions bind actor, Build, current Version, Known Good Version, protected quality, and current decision revision. |
| 8 | Pass | Duplicate, stale, superseded, offline, already-decided, and permission-revoked behavior is part of the state contract. |
| 9 | Pass | Delivered, acknowledged, decision pending, Build resumed, failure, and recovery are distinct. |
| 10 | Pass | Tap opens the exact Canvas comparison with selected quality and return context. |
| 11 | Pass | Desktop web, compact web/PWA, iPhone/iPad, and push share the same semantic payload and legal actions. |
| 12 | Pass | Time to informed decision, reversal, stale action, interruption dismissal, and trust are measurable. |
