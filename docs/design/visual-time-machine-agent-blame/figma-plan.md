# Figma design plan

## File and page strategy

Continue in the current editable authority:

- **File:** Agent OS Product Reset
- **Key:** `FIGMA_FILE_KEY_1`
- **Current revision:** Work cutover · v1.2.2

Add one current page after Library & Settings and before Change log:

`07 Visual history & provenance · CURRENT`

Rename the existing change-log page only if ordering requires it; its semantic
name remains Change log. Archived pages are untouched.

The page is an additive future-feature exploration. It does not replace the
official Work / Canvas / Builds pages until an implementation mission and owner
decision promote it.

## Native-first write rules

- Reuse `WC · Primitives`, `WC · Color`, `WC · Metrics`, `WC · Motion & Targets`,
  and `WC · Typography` variables.
- Reuse the five WC text styles and eleven existing component families.
- Create file-local components because the linked external libraries do not
  contain product-specific timeline, attribution, or recovery primitives.
- Build every board from native Figma frames, text, variables, Auto Layout,
  components, variants, and constraints.
- Do not paste screenshots as final UI. Product previews inside Version cards
  may use the current Canvas reference images only as clearly labeled example
  content.
- Load Instrument Serif, Inter, and IBM Plex Mono before creating text. The
  editable proof boards use the current WC Inter interface style because the
  Figma screenshot runtime did not render local SF Pro text reliably; native
  implementation still maps this hierarchy to SF Pro and native metrics.
- Describe consequential components with data identity and degraded-state
  behavior.

## Component inventory

### New component sets

1. `WC / History / Version card`
2. `WC / History / Timeline marker`
3. `WC / History / Replay strength`
4. `WC / Compare / Mode control`
5. `WC / Compare / Identity bar`
6. `WC / Blame / Attribution summary`
7. `WC / Blame / Causal step`
8. `WC / Constraint / Protected quality`
9. `WC / Recovery / Consequence panel`

### Compositions that reuse existing sets

- Candidate direction card
- Drift / Needs you decision card
- Restore pending and completed Build rows
- Compact and native decision sheets

## Board inventory

### A. Feature contract and object map

**Frame:** 1440 × 1024

Shows Work → Build → Version → comparison/attribution → recovery → new Build,
the four replay-strength levels, core vocabulary, and non-destructive lineage.
This is design documentation, not a consumer screen.

### B. Component contact sheet

**Frame:** 1440 × 1500 or content-hugged equivalent

Shows every new family in representative states, source object, variant axes,
and accessibility/state notes. Existing WC components appear only where they
demonstrate composition reuse.

### C. Desktop Canvas · visual timeline

**Frame:** 1440 × 1024

- Existing desktop Work/Canvas navigation and studio language.
- Large current preview.
- Bottom visual timeline with Versions 11–15.
- Version 12 Known Good selected.
- One primary action: **Compare with current**.
- Secondary actions appear in the selected Version detail region.
- Technical provenance remains collapsed.

### D. Desktop Compare · current vs Known Good

**Frame:** 1440 × 1024

- Full-screen Canvas comparison.
- Identity bar with Version 12 Known Good and Version 15 Current.
- Side by side default; Overlay and Changes available.
- Matched `390 × 844` mobile-home capture.
- Primary action **Restore this version**.
- Secondary **Fix forward** and **Fork a direction**.

### E. Agent Blame · Why did this change?

**Frame:** 1440 × 1024

- Current preview with mobile navigation selected.
- Right inspector with **Exact** attribution summary.
- Intent, Build, Correction, Review, and Delivery causal steps.
- Primary **Compare before and after**.
- **Protect this quality** and technical evidence one level deeper.

### F. Restore confirmation and result

**Frame:** 1440 × 1024 storyboard

Shows four moments without conflation:

1. consequence confirmation;
2. request accepted;
3. reproduction pending;
4. Version 16 current, restored from Version 12.

Includes a parallel honest failure state where source is restored but runtime
replay fails.

### G. Compact web / iPhone visual history

**Frames:** 390 × 844 compact web and 393 × 852 iPhone

- Same Work and Build semantics.
- Large result, snapping Version carousel, selected Known Good.
- Bottom sheet for Compare/Restore/Fork.
- Native iPhone version uses platform navigation and native sheet behavior;
  compact web remains product-composed.

### H. iPad Canvas + provenance inspector

**Frame:** 1194 × 834

- Canvas remains primary.
- Bottom filmstrip plus right inspector.
- Keyboard and Pencil paths are additive.
- No desktop sidebars compressed into the canvas.

### I. Multi-candidate direction gallery

**Frame:** 1440 × 1024

Three product-named directions under normalized capture conditions. Shows
observed evidence and limitations before secondary engine metadata. Primary
action **Compare directions**; selection happens only after focused compare.

### J. Autopilot divergence · Needs you

**Frame:** 1440 × 1024 plus compact semantic card

Shows the protected-quality decision, exact current/Known Good pair, and
**Compare with Known Good** / **Keep building**. Also shows stale and resolved
states so the card cannot outlive the decision.

### K. Flow board

**Frame:** 1800 × 1400 or content-hugged equivalent

Maps recovery, attribution, autonomous drift, candidate selection, and
unreplayable-Version flows. Each step uses user-facing Work / Canvas / Builds
language and names the durable receipt or preserved object at consequential
boundaries.

## Layout principles

- Canvas remains the largest visual mass.
- Timeline is a filmstrip, not an analytics chart.
- The selected Version gets one calm detail region; avoid a card grid of all
  metadata.
- Compare temporarily takes over the working area because comparison is the
  current job.
- Attribution is an inspector, not a graph visualization.
- Causal steps use typography, sequence, and fine rules; model logos and glowing
  agent avatars are excluded.
- Semantic color is sparse: indigo selection, sage success/Known Good, amber
  decision, red failure. Status also has text and shape.
- Technical references use IBM Plex Mono only where identity is needed.

## Proof and publication checklist

1. Inspect page hierarchy and component-set naming.
2. Verify every component uses current WC variables/styles or record the
   exception.
3. Inspect all boards at page scale and representative zoom.
4. Screenshot component contact sheet, desktop timeline, compare, Agent Blame,
   compact/iPhone, iPad, divergence, and flow board.
5. Check clipping, Auto Layout warnings, empty text, font substitution,
   contrast, and touch-target sizing.
6. Compare new boards next to current Canvas and Builds references for family
   resemblance.
7. Record final page/component/frame node IDs in `feature-manifest.json`, the
   UI Atlas, and the Work / Canvas / Builds reference manifest.
8. Add a visible Change log entry with date, scope, status, and source branch.
9. Create a named Figma version only after an owner decision promotes the
   future exploration into the official product publication.

## Phase checkpoints

- **Phase 0 complete:** current file, variables, styles, components, libraries,
  references, and product flows inspected; gap inventory above is locked.
- **Phase 1 complete:** current variables and styles reused; no new product
  tokens were required.
- **Phase 2 complete:** nine component sets created and validated.
- **Phase 3 complete:** eleven editable boards built from current WC primitives
  and the new component sets.
- **Phase 4 complete:** boards inspected, corrected, rendered, hashed, and
  registered in the repository and Agent Atlas. A visible future-feature
  receipt was added to Change log. A named Figma version was intentionally not
  created because this work has not been promoted into the official product
  publication.
