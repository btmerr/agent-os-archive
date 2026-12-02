# Agent OS product design authority

Status: **current**

pinned-by: tests/test_ios_theme.py — token/icon regeneration is diffed
against this document's tables; edits here must keep the generators green.

Approved direction: **Work / Canvas / Builds**

This document is the repository entry point for Agent OS product design. The
former Inbox / Fleet / Missions / System command-center direction and Design
System 2.0 cockpit styling are retired. They remain visible in Git history and
dated research only; they must not guide new product work.

## Authority order

When two sources disagree, use this order:

1. `work-canvas-builds/reference-manifest.json`
   defines product surfaces, behavior, terminology, state coverage, responsive
   targets, and exact Figma node IDs.
2. The images in [`work-canvas-builds/references/`](work-canvas-builds/references/)
   define composition, hierarchy, density, color, and platform adaptation.
3. [`work-canvas-builds/tokens.json`](work-canvas-builds/tokens.json) and the
   component contact sheet define the shared visual vocabulary.
4. Figma **Agent OS Product Reset** (`FIGMA_FILE_KEY_1`) is the editable
   authority. Only the nine pages recorded as current in the manifest belong to
   this system.
5. Repository code is functional truth; inspected runtime renders are final
   implementation proof.

The operational cockpit, older Figma pages, `UX2_PROPOSAL.md`, Mission Atelier
reset studies, and historical Atlas specimens are not current product
authority.

## Product model

- **Work** is where a person explores, writes, asks questions, attaches
  references, and decides what matters.
- **Note** is the document view inside a Work item.
- **Canvas** is the visual view inside a Work item. It is not a top-level
  destination.
- **Builds** are delegated executions created from approved Work.
- **Library** holds durable Knowledge and accepted Visuals, each linked to its
  originating Work and proof.
- **Settings** is subordinate account and system access, not a fourth primary
  destination.

The global navigation is exactly **Work / Builds / Library**. A Work item
switches between **Note / Canvas**. The handoff action is **Handle it**.

Internal Mission, Run, Decision, Evidence, Review, PullRequest, and Receipt
records remain authoritative backend facts. The consumer interface projects
them into Work and Build language without weakening their integrity rules.
Build is a projection over those records, not a new graph node.

## Product vocabulary

Use in the product interface:

- Work
- Note
- Canvas
- Builds
- Library
- Knowledge
- Visuals
- Building
- Needs you
- Ready to review
- Finished
- Couldn’t finish
- Stopped
- Handle it
- Keep working
- Ask for changes
- Open draft PR
- Accept into Library
- Use in Work

Do not use in the consumer interface:

- Mission
- Shaping
- Brain
- Director
- cockpit
- queue
- artifact graph
- autonomous run
- SPEC_READY, RUNNING, DRAFT_READY, RECOVERY_REQUIRED, or other raw lifecycle
  labels

Those terms remain valid in operator tooling, APIs, logs, source code, and
documentation about the execution system.

## Information architecture

### Work

Work Home contains one context composer and a quiet Continue list. A Work item
is a durable mutable workspace with stable identity, repository, Note, Canvas,
attached references, accepted suggestions, revision history, and related
Builds. It is not a dashboard, chat transcript, activity feed, or renamed Idea.

Work Note is a calm document. Contextual help anchors to the passage it
explains. Suggestions expose **Ask / Use / Undo**: Ask inserts a question into
the unsaved draft, Use records an accepted source snapshot without rewriting
the draft, and Undo appends a restoring Work revision. **Save** appends an
immutable successor revision and reports a visible conflict if another tab
saved first. Draft, selection, revision scope, scroll position, and return
locus survive safe navigation, live updates, and failure.

The handoff panel states the consequence before commitment: the exact Work
revision, repository, constraints, and accepted context become a Build. It
names the saved revision used for planning; an unsaved draft is saved first.
**Handle it** performs that revision-bound handoff. **Keep working** restores
focus without discarding anything.

### Canvas

Canvas shares identity and revision history with its Work. Desktop web supports
focused editing. Compact web and iPhone prioritize review, annotation, compare,
and direction choice. iPad makes editing first-class. A compact Canvas is never
a scaled-down desktop canvas.

### Builds

Builds presents delegated work as a readable history with six total states:

| Product state | Meaning |
| --- | --- |
| Building | Planning or execution is actively progressing |
| Needs you | A real decision, clarification, approval, or recovery choice is open |
| Ready to review | A real code or visual result exists with reviewable proof |
| Finished | A durable merge, settlement, or accepted-result receipt exists |
| Couldn’t finish | Work ended unsuccessfully and no current decision can continue it |
| Stopped | A durable person-initiated cancellation exists |

The server owns this mapping. Clients do not infer it from color, progress
text, or isolated raw states.

Build detail favors chronology, current action, proof, and recovery. Operational
internals remain behind disclosure. A result returns to its originating Work.

### Library

Knowledge begins with real Memory records. Visuals contain accepted,
digest-addressed outputs. Library cards never use Atlas references, design
fixtures, or repository screenshots as fictional user content. **Use in Work**
creates a real attachment with provenance.

## Visual system

Exact values live in [`work-canvas-builds/tokens.json`](work-canvas-builds/tokens.json).

### Color

| Token | Value | Job |
| --- | --- | --- |
| Content | `#FAF9F7` | quiet document ground |
| Studio | `#F2F4F7` | tools, handoff, secondary working regions |
| Ink | `#1F2328` | primary content |
| Secondary | `#6B7280` | supporting text |
| Indigo | `#3A2D7C` | primary action, selection, focus |
| Sage | `#4D7C59` | accepted and finished truth |
| Amber | `#B87400` | real human attention |
| Red | `#C62828` | destructive action and failure |

State always combines words with icon or shape; color is never the only cue.
The global Needs-you signal appears only when a real open decision exists.

### Typography

- Work and page titles: Instrument Serif, 36px, semibold.
- Native title mapping: New York.
- Section headings: Inter, 16px, semibold.
- Body: Inter, 14px, regular.
- Caption: Inter, 12px, regular.
- Exact references: IBM Plex Mono, 12px, regular.
- Native interface/reference mapping: SF Pro / SF Mono.

Serif gives Work a document voice. Sans serif carries controls and readable
product copy. Monospace is reserved for exact references; it is not the product
personality.

### Space, shape, motion, and targets

- Spacing: `4, 8, 12, 16, 24, 32, 48, 64`.
- Radii: `2, 4, 6, 8, 12, 16`.
- Motion: 140ms quick, 220ms standard.
- Reduced motion removes spatial transitions while preserving state changes.
- Minimum target: 40px web, 44pt Apple platforms.
- Use fine neutral rules, abundant whitespace, and almost no elevation.
- A card or border must express an object, action, state, or real containment
  boundary.

Reject terminal cosplay, orange cockpit styling, dark-mode bias, dashboard
mosaics, card-on-card containment, pill swarms, purple glow, decorative agent
glyphs, fake progress, and generic AI narration.

## Component authority

The current Figma component families are:

1. Navigation item
2. Work view switch
3. Work composer
4. Canvas annotation
5. Work handoff
6. Build state badge
7. Build row
8. Review decision
9. Notification card
10. Settings toggle
11. Settings control row

The contact sheet additionally defines breadcrumbs, attention indicator, Work
header, outcome statement, document sections and constraints, closed/open
annotations, context composer, Canvas tiles and selection handles, comment pin,
contextual toolbar, zoom/fit/outline, sync states, compare, Build summaries,
proof disclosure, and all control states.

## Responsive contract

- **Desktop web:** horizontal Work / Builds / Library navigation and a quiet
  centered workspace. Build detail may pair chronology with one small current-
  activity aside.
- **Compact web:** touch recomposition with direct decisions and preserved
  context; never desktop scaled down.
- **iPhone:** native bottom navigation, safe areas, sheets, and thumb-reachable
  decisions.
- **iPad:** Canvas editing is first-class with pointer, keyboard, and
  Pencil-sized controls.
- **Push:** interrupt only for Needs you, Ready to review, or a configured
  terminal failure whose consequence warrants interruption.
- **Native macOS:** deferred; desktop web is the wide-screen target.

## Truth and interaction rules

- No fixture, fake identity, fake attention count, invented evidence, inferred
  completion, fabricated cost, or enabled dead control may appear in product
  UI.
- Acknowledgement, pending work, completion, failure, and recovery are distinct.
- Frequent reversible actions offer a specifically named Undo.
- Consequential actions name target, scope, effect, and reversibility.
- Code and visual review actions use effect-specific verbs. A generic
  **Accept result** is forbidden when its durable effect is ambiguous.
- **Ask for changes** must create a supported digest-bound successor or revision
  path.
- Finished and Ready to review follow durable proof, never optimistic client
  inference.
- Loading, empty, stale, offline, permission, conflict, partial, failure,
  success, long-content, and recovery states are designed deliberately.
- Focus, selection, active mode, checked state, and pending action remain
  visually and behaviorally distinct.

## Implementation and proof

The intended sequence is:

1. Shared tokens and primitives.
2. Work Home and Work Note with durable real data.
3. Consequence-bound Handle it handoff.
4. Note / Canvas switching and durable visual references.
5. Builds list, detail, decisions, and result review.
6. Library Knowledge, then accepted Visuals.
7. Native iPhone parity, then iPad Canvas.
8. Focused push and Settings.

For every changed web surface:

- compare the runtime with its exact Figma frame;
- inspect 1440×1024, 768×1024, and 390×844 where phone-web behavior matters;
- exercise reachable system and content stress states;
- verify mouse, touch, keyboard, focus return, 200% text, reduced motion, and
  screen-reader names;
- preserve drafts, selection, scope, Canvas state, and return position;
- verify every visible control works or is removed.

Figma CURRENT pages and primary nodes:

Official named Figma version: `Work cutover · v1.2.2`.

| Page | Page node | Primary frames |
| --- | --- | --- |
| Official direction | `103:2` | current cover `103:3` |
| Visual references | `82:573` | repository reference set |
| Foundations | `81:5` | documentation `97:2` |
| Components | `85:2` | component families `85:*`–`87:*` |
| Work | `90:2` | Home desktop `104:41`, Home mobile web `105:41`; Note desktop `90:6`, Note mobile web `90:38`, iPhone `90:68`, iPad `90:94` |
| Canvas | `92:2` | desktop `92:6`, compact `92:52`, iPhone `92:83`, iPad `92:114` |
| Builds | `94:2` | desktop `94:6`, compact `94:73`, native states `94:127`–`94:253` |
| Library & Settings | `95:2` | Library Knowledge desktop `95:6`, iPhone `95:92`; Settings `95:62`, push `95:150`–`95:171` |
| Change log | `109:2` | current revision `109:3` |

## Transitional native token appendix

The shipped iOS app still generates its legacy cockpit token layer from the
three fenced tables below. These tables exist only to keep that shipped binary
and its drift test reproducible until the published Work / Canvas / Builds
native migration reaches the relevant files. They do **not** override
`work-canvas-builds/tokens.json`, the Figma CURRENT pages, or any new web work.
Do not add new product guidance here.

<!-- BEGIN IOS-TYPE-ROLES -->
| role | voice | size | weight | style | job |
| --- | --- | --- | --- | --- | --- |
| `question` | proportional | 17 | semibold | headline | the human decision question / surface headline |
| `narrative` | proportional | 15 | regular | body | prose, rationale, consequence copy |
| `caption` | proportional | 12 | regular | footnote | secondary human metadata |
| `identifier` | mono | 13 | regular | body | mission IDs, hashes, digests |
| `command` | mono | 13 | regular | body | commands and writable paths |
| `stage` | mono | 12 | semibold | caption | RUN / VERIFY / REVIEW / DELIVER labels |
| `receipt` | mono | 12 | regular | footnote | receipts, timestamps, cost |
| `evidence` | mono | 12 | regular | footnote | aligned evidence excerpts |
<!-- END IOS-TYPE-ROLES -->

<!-- BEGIN IOS-COLOR-TOKENS -->
| slot | dark (default) | light | job |
|---|---|---|---|
| `--bg` | `#0b0e0c` | `#f4f2ec` | ground (green-biased near-black / warm paper) |
| `--surface` | `#10140f` | `#fbfaf6` | cards, selected rows |
| `--ink` | `#c8d1c0` | `#26291f` | text |
| `--ink-dim` | `#74826d` | `#706e61` | labels, metadata |
| `--line` | `#222b20` | `#cfcabb` | hairlines, borders |
| `--amber` | `#ffb454` | `#a05e00` | **RESERVED: needs-you only** |
| `--green` | `#7fd962` | `#3d7a2e` | running / healthy / merged |
| `--red` | `#f07178` | `#b03038` | failed / recovery / deny |
| `--focus` | `#9fd8ff` | `#2456c9` | keyboard focus ring only |
<!-- END IOS-COLOR-TOKENS -->

The app icon has its own explicit color binding. Token-backed rows resolve
through `IOS-COLOR-TOKENS`; the one icon-specific row is not a product token
and must not be substituted into runtime UI.

<!-- BEGIN IOS-ICON-COLOR-AUTHORITY -->
| slot | authority | appearance | ruling |
| --- | --- | --- | --- |
| `icon-background` | `--bg` | dark | existing `--bg` token identity |
| `icon-connector` | `#6d7a66` | icon-specific | icon-specific authority; owner-approved 2026-08-25 to keep current shipped pixels (do not adopt `--ink-dim`) |
| `icon-amber` | `--amber` | dark | existing `--amber` token identity |
<!-- END IOS-ICON-COLOR-AUTHORITY -->

<!-- BEGIN IOS-GRID-TOKENS -->
| token | value | job |
| --- | --- | --- |
| `bodyPt` | `13` | body type |
| `densePt` | `12` | dense tables |
| `rowPt` | `20` | vertical quantum at 13pt body |
| `touchMinPt` | `44` | minimum native touch target |
<!-- END IOS-GRID-TOKENS -->
