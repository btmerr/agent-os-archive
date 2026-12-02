# Work Canvas implementation guidance

Status: **current subordinate guidance**

Canvas is the visual view inside a Work item. It is not a separate product,
top-level destination, or hidden agent workspace. The product model,
terminology, visual system, responsive contract, and proof requirements in
[`DESIGN_SYSTEM.md`](DESIGN_SYSTEM.md) and
`work-canvas-builds/reference-manifest.json`
govern this document.

The former top-level product named “Design” and the Mission Atelier candidate
direction are retired. Their useful persistence and object-model findings are
carried forward here without their navigation, palette, or product vocabulary.

## Purpose

Canvas lets a person develop and review visual directions while keeping the
goal, Note, references, decisions, and returned Build results attached to the
same Work.

Canvas is not:

- a decorative prompt box;
- a replacement for Figma;
- a generic whiteboard detached from Work;
- an operational graph browser;
- a place for hidden chain-of-thought;
- a source of fictional product evidence.

## Relationship to Work, Builds, and Library

- Note and Canvas share one Work ID, repository, revision model, references,
  and Build history.
- **Handle it** snapshots the selected Work revision, including accepted Canvas
  content, into a delegated Build.
- A Build may return a proposed visual result to the originating Work.
- Accepted Visuals enter Library with source Work, source Build, digest,
  dimensions, MIME type, acceptance receipt, and provenance.
- **Use in Work** creates a real reference attachment; it never duplicates an
  unlabeled screenshot.

## Persistence

Work drafts and Canvas documents remain outside the append-only artifact graph
because they are mutable working state. Publication and handoff are explicit
legal actions that bind an exact revision and produce durable graph provenance
or receipts.

Each Canvas document records:

- Work ID and optimistic revision;
- stable object IDs;
- object type, bounds, order, and parent/group;
- content or digest-addressed asset reference;
- selection and accepted/rejected direction state;
- comments and annotations;
- created/updated timestamps and responsible actor;
- sync version and conflict information.

Writes are atomic. A version conflict never silently overwrites newer work.
Offline edits remain visibly local until synchronized; conflict, syncing,
available, offline, and stale are distinct states.

## Canvas objects

The first production object set is intentionally bounded:

- frame;
- text or note;
- image or visual reference;
- Work/Build/Library artifact card;
- group;
- connector;
- annotation/comment pin.

Every object is keyboard-selectable and addressable by a stable semantic name.
Selection handles, rejection state, comments, and sync state must not rely on
color alone.

## Interaction model

### Desktop web

Desktop supports focused composition:

- pan and zoom;
- fit and outline;
- select and multi-select;
- move, resize, group, and reorder;
- create frames, text, images, and connectors;
- attach Library references;
- comment and annotate;
- compare directions;
- select or reject a direction;
- undo and redo;
- save and recover from conflict.

Contextual tools appear near the selection. They do not occupy permanent space
when no relevant object is selected.

### Compact web and iPhone

Compact surfaces prioritize review:

- view one direction at a time;
- fit to the relevant frame;
- comment or ask about a selected object;
- compare before and proposed;
- select or reject a direction;
- inspect source and proof;
- return to the exact Work locus.

Precision multi-object editing is not required on phone. A compact Canvas must
not be a scaled or clipped desktop canvas.

### iPad

iPad supports first-class editing with:

- multitasking-safe layout;
- pointer and keyboard operation;
- Pencil-sized controls;
- direct manipulation without hover dependency;
- inspector or tool regions that recompose with window size;
- the same Work identity, object model, and conflict behavior as web.

## Agent participation

Agents operate only on the Work and Canvas scope the person selected. The
interface shows:

- requested outcome;
- selected objects and attached sources;
- allowed action;
- current accepted/pending state;
- returned proposal;
- provenance and uncertainty;
- revision or Build that would be affected.

Agent suggestions remain proposals until the person uses them. **Ask**, **Use**,
**Undo**, **Ask for changes**, direction selection, and result acceptance have
distinct durable effects. Agent narration never substitutes for proof.

## Visual results

A visual Build result includes:

- source Work revision;
- before and proposed assets;
- change summary;
- checks or proof actually performed;
- digest and asset metadata;
- supported review actions.

Use effect-specific controls:

- **Compare**
- **Open full screen**
- **Ask for changes**
- **Accept into Library**
- **Use in Work**

Do not use a generic **Accept result** when acceptance, publication, Library
entry, or external delivery would have different effects.

## Figma and UI Atlas

Figma remains the editable authority for product screens, component anatomy,
variables, responsive intent, and interaction-state specification.

UI Atlas is the repository-owned visual-library implementation. It may hold
components, screens, states, flows, Figma links, runtime proof, and historical
references. It does not define consumer navigation or override the Work /
Builds / Library authority.

Atlas references appear in the user’s Library only when they are deliberately
accepted as real Visual assets with provenance. Design-authority images are not
automatically product content.

## Accessibility and recovery

- Primary interaction is keyboard-completable on web.
- Focus remains visible and returns to the invoking control after temporary
  layers close.
- Important controls meet 40px web and 44pt Apple target minimums.
- Zoom, selection, and status are available without hover.
- 200% text does not obscure the selected object’s actions.
- Reduced motion removes spatial animation while preserving state change.
- Undo, reload recovery, version conflict, offline, sync failure, missing
  asset, permission, and long-content states are explicit.
- Back and close preserve selection, viewport, draft, and return locus.

## Implementation order

1. Durable Work Note and handoff.
2. Shared Work/Canvas revision contract.
3. Desktop Canvas object kernel and save/recovery.
4. Reference attachment and annotation.
5. Direction compare/select/reject.
6. Compact and iPhone review composition.
7. Visual Build result review.
8. Accepted Visuals in Library.
9. iPad editing.

Do not block the real Work Note and Build journey on an infinite-canvas feature
set. Expand Canvas only through coherent, proven slices.

## Required proof

Use the exact CURRENT Canvas frames:

- desktop `92:6`;
- compact web `92:52`;
- iPhone `92:83`;
- iPad `92:114`.

For each implemented composition, exercise selection, edit or review,
annotation, compare, undo, reload, offline, conflict, missing asset, long
content, keyboard, touch, reduced motion, and return-to-Work behavior as
applicable. A screenshot without working persistence and recovery is not Canvas
proof.
