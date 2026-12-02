# Visual Time Machine + Agent Blame

**Status:** Browser vertical slice implemented; native capture/reproduction adapters remain future work

**Date:** 2026-07-31

**Product model:** Work / Canvas / Builds / Library

**Figma:** [07 Visual history & provenance · CURRENT](https://www.figma.com/design/FIGMA_FILE_KEY_1/Agent-OS-Product-Reset?node-id=151-2)

## Purpose

This package turns the product thesis in
[`2026-07-31-visual-time-machine-agent-blame.md`](../../../corpus/notes/2026-07-31-visual-time-machine-agent-blame.md)
into the experience authority and implementation receipt for the first
truthful browser vertical slice.

The defining loop is:

```text
recognize a visual version
  -> understand what changed and why
  -> compare it with the current result
  -> restore, fork, fix forward, or protect a quality
  -> let Agent OS continue from an explicit reference
```

The feature is not a new top-level destination. It extends the existing product
objects:

- **Work** owns intent, annotations, and protected qualities.
- **Canvas** owns live preview, visual history, comparison, and the action
  **Why did this change?**
- **Builds** create visual versions and expose honest capture/replay status.
- **Library** retains accepted visuals and reusable references.

Operational graph nodes, commits, prompt digests, model sessions, and raw run
states remain available as provenance one level deeper. They do not become the
main creative interface.

## Authority and boundaries

This package extends, and does not replace:

1. [`DESIGN_SYSTEM.md`](../DESIGN_SYSTEM.md)
2. `work-canvas-builds/reference-manifest.json`
3. the current Work / Canvas / Builds Figma publication
4. the cross-surface rules in `ui-surface-parity`

The current visual system remains unchanged: Instrument Serif for work titles,
Inter for product UI, IBM Plex Mono for technical references, warm content
surfaces, cool studio surfaces, fine rules, almost no elevation, and restrained
use of semantic color. This feature must feel like a natural layer of Canvas,
not a new dashboard or developer console.

The implemented browser slice remains bounded by the evidence the engine can
prove. It does not imply that every historical Build has a Visual Version, that
native clients have adopted the feature, or that runtime reproduction has
succeeded when only source identity survives.

## Package map

| Artifact | Purpose |
| --- | --- |
| [`experience-contract.md`](experience-contract.md) | People, objects, attention sequence, copy, states, recovery, accessibility, and deterministic design gate |
| [`component-spec.md`](component-spec.md) | Reusable component families, variants, anatomy, behavior, and responsive rules |
| [`flows.md`](flows.md) | End-to-end recovery, attribution, protected-quality, candidate, and failure paths |
| [`figma-plan.md`](figma-plan.md) | Editable page, board, component, naming, and proof inventory |
| `feature-manifest.json` | Machine-readable object, state, action, surface, component, board, and flow inventory |

The repository-owned Agent OS UI Atlas links the same objects, components,
views, and flows. Final Figma node IDs and rendered proof hashes are recorded
in `feature-manifest.json`.

## Delivered design proof

The editable Figma page contains nine component sets, eleven boards, five
end-to-end flows, a visible feature receipt in Change log, and responsive
compositions for desktop web, compact web, iPhone, and iPad. Nine native Figma
prototype reactions now connect the existing Canvas, Compare, Agent Blame,
Restore, compact-web, and iPhone controls. No named Figma version was created.

[Open the clickable prototype at Desktop Canvas](https://www.figma.com/proto/FIGMA_FILE_KEY_1/Agent-OS-Product-Reset?node-id=158-132&starting-point-node-id=158-132&scaling=scale-down-width&content-scaling=fixed).

| Proof | Repository render | Editable Figma board |
| --- | --- | --- |
| Component system | `component-contact-sheet.png` | [Component contact sheet](https://www.figma.com/design/FIGMA_FILE_KEY_1/Agent-OS-Product-Reset?node-id=156-2) |
| Visual timeline | `desktop-visual-timeline.png` | [Desktop Canvas timeline](https://www.figma.com/design/FIGMA_FILE_KEY_1/Agent-OS-Product-Reset?node-id=158-132) |
| Compare | `desktop-compare.png` | [Current vs Known Good](https://www.figma.com/design/FIGMA_FILE_KEY_1/Agent-OS-Product-Reset?node-id=159-159) |
| Agent Blame | `agent-blame.png` | [Why did this change?](https://www.figma.com/design/FIGMA_FILE_KEY_1/Agent-OS-Product-Reset?node-id=160-170) |
| Append-only recovery | `restore-storyboard.png` | [Restore confirmation and result](https://www.figma.com/design/FIGMA_FILE_KEY_1/Agent-OS-Product-Reset?node-id=161-195) |
| Responsive surfaces | `compact-iphone-visual-history.png` and `ipad-canvas-provenance.png` | [Compact web + iPhone](https://www.figma.com/design/FIGMA_FILE_KEY_1/Agent-OS-Product-Reset?node-id=162-205) · [iPad](https://www.figma.com/design/FIGMA_FILE_KEY_1/Agent-OS-Product-Reset?node-id=163-205) |
| Multi-agent autonomy | `multi-candidate-gallery.png` and `autopilot-divergence.png` | [Candidate gallery](https://www.figma.com/design/FIGMA_FILE_KEY_1/Agent-OS-Product-Reset?node-id=164-205) · [Protected-quality divergence](https://www.figma.com/design/FIGMA_FILE_KEY_1/Agent-OS-Product-Reset?node-id=165-214) |
| Flow authority | `flow-board.png` | [Flow board](https://www.figma.com/design/FIGMA_FILE_KEY_1/Agent-OS-Product-Reset?node-id=166-205) |

## Delivered browser and engine slice

The production Canvas now loads one shared Visual History component in two
strictly separated modes:

- Default mode reads the live append-only API and is labelled **Live history**.
- `?visual-history=fixture` runs the interactive proof data locally, is labelled
  **Prototype data**, and never sends Known Good or restore mutations.

The live engine contract is implemented in `agentos/visual_history.py` without
growing the graph taxonomy:

| Product fact | Durable representation |
| --- | --- |
| Visual Version | immutable `Evidence` node with `kind: visual_version` |
| Preview | content-addressed bytes under the private state-root artifact store |
| Known Good | owner-created `Receipt`; a later designation supersedes the earlier receipt |
| Restore request/result | append-only `Receipt` records linked to the selected Version |
| Restored Build | the existing owner-spec path creates a normal digest-bound `SPEC_READY` Mission/Build |

The restore action refuses a visual-only Version, refuses an unavailable Git
commit, preserves the evidence in both cases, and never resets, rebases,
force-pushes, or deletes later history. A successful restore creates a new
Build that still requires the ordinary owner approval before execution.

The browser proof exercised timeline selection, keyboard-operated
Split/Overlay/Difference comparison, Agent Blame, focus return, Known Good
semantics, a visual-only degraded Version, restore confirmation, an explicit
fixture result, a real API restore result, a live empty state, reduced motion,
and 768 × 1024 plus 390 × 844 compact viewports with no page-level horizontal
overflow.

The reconciliation proof places the isolated Figma authority on the left and
the production Canvas integration on the right. The implementation deliberately
keeps the existing Work title, editable Canvas, and application navigation
above Visual History; within that host, it preserves the Figma flow hierarchy,
selected-version inspector, replay-strength language, primary comparison action,
append-only restore action, and horizontal version timeline.

| Runtime proof | Artifact |
| --- | --- |
| Fixture timeline · desktop | `fixture-timeline-1440x1000.png` |
| Compare · desktop | `fixture-compare-1440x1000.png` |
| Agent Blame · desktop | `fixture-agent-blame-1440x1000.png` |
| Visual-only degraded state | `fixture-degraded-1440x1000.png` |
| Restore confirmation | `fixture-restore-confirm-1440x1000.png` |
| Timeline · compact/tablet | `fixture-timeline-390x844.png` · `fixture-timeline-768x1024.png` |
| Compare · compact | `fixture-compare-390x844.png` |
| Live empty state | `live-empty-768x1024.png` |
| Live restore result | `live-restore-result-1440x1000.png` |
| Figma ↔ production reconciliation | `reconciliation-timeline.png` |
| Machine-readable run | [`observations.json`](runtime-proof/observations.json) |

## Surface parity receipt

The authoritative facts are shared server records: a Visual Version is
`Evidence`, Known Good is an owner Receipt, and restore creates an ordinary
digest-bound Build in the existing six-state projection.

- Desktop and compact web render those same facts through one component and
  one API contract; neither client derives stronger replay or attribution
  claims.
- iPhone and iPad interaction semantics are recorded in the CURRENT Figma
  boards, but the controls are not yet exposed in the native app. That is a
  visible rollout difference rather than a contradictory action: native has no
  alternate rollback, restore, or Known Good meaning. Native rendering remains
  the next rollout phase.
- This slice does not change Build state labels, result acceptance, Library
  provenance, or notification eligibility. A restored Build uses the existing
  **Needs you** contract, so push remains governed by the current shared
  semantic notification payload rather than new Visual History copy.
- Loading, empty, visual-only degradation, source-unavailable failure,
  confirmation, and successful Build creation are represented. Automatic
  capture, offline reproduction, and native/device proof remain explicitly
  outside this browser vertical slice.

## Product vocabulary

Use these words in consumer surfaces:

| Concept | Consumer copy | Notes |
| --- | --- | --- |
| Captured project state | **Version** | A recognizable visual result; technical strength appears in details |
| Trusted version | **Known Good** | Append-only owner designation, never silently inferred |
| Inspect two versions | **Compare** | Side by side first; Overlay and Changes are optional modes |
| Start again from a version | **Restore as new build** | Preserves the current version and later history |
| Explore independently | **Fork a direction** | Creates a separate Build lineage |
| Explain provenance | **Why did this change?** | User-facing action; Agent Blame is the internal feature name |
| Carry a quality forward | **Protect this quality** | Writes an explicit constraint into Work |
| Continue from a reference | **Fix forward from this version** | New bounded Build; not a hidden mutation |

Avoid **rollback**, **reset**, **checkout**, **run**, **mission**, **graph node**,
**prompt trace**, and raw lifecycle tokens in the primary experience.

## Non-negotiable product truths

1. A screenshot is not automatically restorable.
2. Restore is append-only and creates a new Build/head.
3. The later exploration remains visible and recoverable.
4. **Known Good** is an owner decision, not a visual score.
5. Attribution states its evidence basis: Exact, Associated, Possible causes,
   or Unknown.
6. A model-written explanation cannot upgrade attribution confidence.
7. Visual difference is evidence, not a definition of design quality.
8. Meaningful drift interrupts only when a decision is required; routine
   progress stays in the durable Build timeline.
9. Selection, comparison context, and return position survive safe navigation,
   stale state, and recoverable failure.
10. Every surface uses the same Work, six Build states, action consequences,
    and restoration receipt semantics.

## Next implementation steps

The clickable Figma flow, shared fixture/live Canvas component, and append-only
engine/API vertical slice are complete. Continue with:

1. connect browser and app-runner capture adapters to the Visual Version API;
2. relaunch and capture the restored Build;
3. append a `visual_version_reproduced` receipt only after visual comparison;
4. bind the selected visual into the next Work instruction;
5. expose restoration lineage in Builds and Library;
6. adopt the shared semantics in native iPhone/iPad and push interruption copy.

Build/screen-level attribution follows. Element-level attribution, native/game
adapters, and proactive autonomous recovery wait until this loop is truthful,
fast, and useful on a real external project.
