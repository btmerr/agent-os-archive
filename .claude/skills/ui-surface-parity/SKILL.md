---
name: ui-surface-parity
description: Keep the Agent OS Work / Builds / Library product consistent across desktop web, compact web/PWA, native iPhone/iPad, and push. Use whenever a consumer-facing state, action, phrase, notification, token, or result contract changes.
---

# Work / Builds / Library surface parity

Agent OS has one consumer product expressed on several devices. People move
between Work on a laptop, a Build decision on a phone, and a review notification
on the lock screen. State or action divergence breaks trust.

## Current authority

Read in this order:

1. `docs/design/DESIGN_SYSTEM.md`
2. `docs/design/work-canvas-builds/reference-manifest.json`
3. `docs/design/work-canvas-builds/references/`
4. `docs/design/work-canvas-builds/tokens.json`
5. Figma `FIGMA_FILE_KEY_1`, the nine current pages recorded in the
   manifest
6. Repository code for behavior and inspected runtime renders for final proof

The old Inbox / Fleet / Missions / System proposal, terminal-cockpit styling,
Mission Atelier reset direction, historical Atlas specimens, and non-CURRENT
Figma pages are not product authority.

## Consumer surfaces

1. **Desktop web** — Work document workspace, Canvas editing, Builds, Library,
   and subordinate Settings.
2. **Compact web/PWA** — touch recomposition of the same product, never a
   shrunken desktop canvas.
3. **Native iPhone** — Work / Builds / Library bottom navigation, native sheets,
   safe areas, 44pt targets, review and decision actions.
4. **Native iPad** — the same product with first-class Canvas editing, pointer,
   keyboard, multitasking, and Pencil-sized controls.
5. **Push** — interruption only for Needs you, Ready to review, or a configured
   terminal failure whose consequence warrants interruption.

Native macOS is deferred. Desktop web is the wide-screen implementation target.

The terminal TUI and legacy cockpit are operator tools. They may expose Mission,
Run, Decision, Evidence, or raw lifecycle vocabulary because their job is
diagnosis. They do not define consumer navigation, visual language, or copy.

## Semantic invariant

Every consumer surface uses:

- Global navigation: **Work / Builds / Library**
- Work views: **Note / Canvas**
- Handoff: **Handle it**
- Build states: **Building / Needs you / Ready to review / Finished /
  Couldn’t finish / Stopped**

Internal Mission, Run, Decision, Evidence, Review, PR, and Receipt records
remain canonical backend facts. A shared server projection maps them into the
six Build states. Clients never derive the mapping independently.

Semantic changes move together:

- state meaning and labels;
- result and recovery actions;
- consequence and approval wording;
- Library provenance;
- notification eligibility and deep links.

Visual implementation follows the approved sequence: desktop and compact web,
then iPhone parity, then iPad Canvas. A recorded transitional visual difference
is allowed during that sequence; contradictory state or action meaning is not.

## Product-truth gate

- Use live API data or an explicitly labeled schema fixture used only for
  testing and proof.
- Never fabricate identity, attention counts, progress, evidence, review,
  delivery, cost, success, Library items, or enabled actions.
- **Finished** requires a durable merge, settlement, or accepted-result receipt.
- **Ready to review** requires a real reviewable result and proof.
- **Needs you** requires a real open decision, clarification, approval, or
  recovery choice.
- **Stopped** requires durable person-initiated cancellation.
- A generic **Accept result** is forbidden when the durable effect is ambiguous.
  Use effect-specific actions such as **Open draft PR**, **Accept into Library**,
  or **Use in Work**.
- **Ask for changes** must create a supported digest-bound revision or successor.

## Composition contract

- Work remains a quiet document workspace, not a dashboard, chat transcript,
  operational feed, or card mosaic.
- Desktop Canvas supports focused editing. Compact/iPhone Canvas prioritizes
  review, annotation, compare, and direction selection. iPad Canvas supports
  first-class editing.
- Build detail favors human chronology, current action, proof, and recovery;
  raw operations stay behind disclosure.
- Library contains real Knowledge and accepted Visuals linked to their Work.
- Push copy contains the exact reason, consequence, safe action, and deep link
  needed at interruption time.

## Required parity and proof workflow

For a user-facing change:

1. Name the affected Work, Build, Library, Settings, or push state and its
   authoritative backend fact.
2. Classify the diff for proportional proof. Shared semantics, payloads, state
   vocabulary, actions, consequences, or controls require alignment across
   every affected desktop web, compact web/PWA, native, and push consumer.
   Surface-specific interaction changes require proof only on affected surfaces. Copy-only or
   non-interactive styling changes that leave semantics, controls, interaction,
   layout behavior, and accessibility behavior unchanged receive focused proof
   without a control or every-surface matrix.
3. For a shared semantic or action change, identify every consumer where its
   meaning appears and update the shared projection or contract before
   surface-specific rendering.
4. For an interaction change, inventory every added or materially changed
   control in each affected workflow.
5. Use the exact Figma CURRENT frame when composition changes; the direction is
   already approved, so do not generate alternate visual systems.
6. Update native and push semantics in the same change when the shared
   vocabulary, action, consequence, control, payload, or notification contract
   changed. A visual rollout may remain transitional without semantic drift.
7. Inspect each affected rendered workflow and its applicable stress,
   resulting, error, and recovery states.

## Proof checklist

- [ ] The proof classification and affected workflows/surfaces are named.
- [ ] Each added or materially changed control maps to its workflow,
      input/action, observed effect, resulting state, and applicable error or
      recovery behavior; screenshots alone do not satisfy this evidence.
- [ ] Representative responsive breakpoints and keyboard, pointer, touch,
      screen-reader, focus, text scaling, and reduced-motion paths are checked
      only where relevant to the changed control, workflow, surface, and risk.
- [ ] Every unexercised control, workflow, breakpoint, input method,
      assistive-technology path, or reduced-motion check is recorded as an
      explicit omission or blocked check, not silently passed.
- [ ] Shared semantic or action changes remain aligned across all affected
      desktop web, compact web/PWA, native, and push consumers.
- [ ] Copy-only or non-interactive styling changes use focused proof and do not
      acquire unrelated surface, modality, breakpoint, or device rituals.
- [ ] Applicable reachable stress, error, recovery, navigation, and persistence
      states retain product truth.
- [ ] No forbidden consumer vocabulary or fabricated product fact remains.
- [ ] Deployed or physical-device proof is required only for changed
      native/mobile surfaces, device-specific defects, release boundaries, or
      stronger repository policy. Simulator and screenshot evidence is labeled
      honestly and never described as physical-device proof.

## Notifications

Use the notification design skill for any push or interruption change. Push
earns interruption only when a person must decide, review, or recover. Routine
Building progress and Finished receipts remain ambient unless an explicit
policy says otherwise. Deep links return to the exact Build decision or result,
and completion returns to the originating Work.

## Related

- `docs/design/DESIGN_SYSTEM.md`
- `docs/design/work-canvas-builds/README.md`
- `docs/design/work-canvas-builds/reference-manifest.json`
- `docs/design/work-canvas-builds/tokens.json`
