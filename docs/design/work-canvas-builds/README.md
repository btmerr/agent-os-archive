# Work / Canvas / Builds design authority

This package is the visual and interaction authority for the next Agent OS
product surfaces. It replaces the operational cockpit as the product-facing
direction without changing the underlying runtime yet.

## Product model

- **Work** is where a person explores, writes, asks questions, and decides what
  matters.
- **Canvas** is a visual view inside a Work item. It is not a separate
  top-level destination.
- **Builds** are delegated executions created from approved Work.
- **Library** holds durable knowledge and accepted **Visuals**. Atlas is the
  repository-owned implementation of that visual library.

The global navigation is **Work / Builds / Library**. A Work item switches
between **Note / Canvas**. The handoff action is **Handle it**.

## Authority order

1. `reference-manifest.json` defines intended behavior, surfaces, and
   implementation fidelity.
2. The images in `references/` define composition, hierarchy, density, color,
   and platform adaptation.
3. `component-contact-sheet.png` defines the shared visual vocabulary.
4. Existing runtime screens and older Atlas/Figma pages are historical
   evidence, not authority for this redesign.

Generated text inside a visual can contain a rendering imperfection. The exact
copy in this document and `reference-manifest.json` wins over image-model
letterforms. Layout and hierarchy still come from the image.

## Canonical language

Use: Work, Builds, Library, Note, Canvas, Building, Needs you, Ready to review,
Finished, Couldn’t finish, Stopped, Handle it.

Do not use in the product interface: Mission, Shaping, Brain, Director,
cockpit, queue, artifact graph, autonomous run.

## Surface contract

- Desktop web uses the quiet document workspace and keeps operations behind
  disclosure.
- Compact web is recomposed for touch; it never shrinks a desktop canvas.
- Native iPhone uses bottom navigation, native sheets, safe areas, and
  thumb-reachable decisions.
- Native iPad makes Canvas editing first-class and supports Pencil-sized tools.
- Push notifications interrupt only for a decision or a reviewable result.
- Native macOS is intentionally deferred; desktop web is the wide-screen
  implementation target for this package.

## Implementation sequence

1. Shared tokens and primitives from the contact sheet.
2. Work home and Work Note.
3. Note / Canvas switching and durable visual references.
4. Builds list and Build detail states.
5. Needs-you and result-review actions.
6. Library / Visuals.
7. Native iPhone parity, then iPad Canvas.
8. Push cards and focused Settings.

Each implemented surface must be visually compared with its reference at the
target viewport. “Same components” is not parity; the hierarchy, whitespace,
copy, and action placement must match.

## Figma status

`Agent OS Product Reset` (`FIGMA_FILE_KEY_1`) is the intended editable
product-wide Figma authority. The Work / Canvas / Builds package is now
published and inspected there as nine current pages: Official direction,
Visual references, Foundations, Components, Work, Canvas, Builds, Library &
Settings, and Change log. Exact page, frame, component, collection, and
proof-image IDs live in `reference-manifest.json`. The old foreign-repository
file remains a linked historical proof, not the current product authority.
