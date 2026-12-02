---
name: ios-liquid-glass-design
description: Design discipline for native iOS apps in the iOS 26 "Liquid Glass" era — where glass belongs (navigation/control layer only, NEVER content), the Regular-variant + restraint laws, concentric shape geometry, accessibility-for-free, the legibility caveat, and how a data-dense / custom-brand app coexists with the native substrate. Use BEFORE designing or restyling any iOS/SwiftUI surface, choosing materials/color/typography/layout/icons, or deciding whether to adopt Liquid Glass vs. hold a custom look. Verified from Apple primary sources 2026-07; pairs with ios-swiftui-craft (the code side) and build-product-ui (the process).
---

# Designing native iOS in the Liquid Glass era (iOS 26+)

Encodes a verified deep-research pass (WWDC 2025 + current HIG, 25/25 claims
confirmed 3-0/2-1, 0 refuted). This is platform guidance for native
iOS/SwiftUI work; `docs/design/DESIGN_SYSTEM.md` remains the current product
design authority. `ios-swiftui-craft` is the implementation companion.

## The one rule that decides a data-dense app

**Liquid Glass is for the navigation/control layer that floats ABOVE content
— never the content layer.** Tab bars, toolbars, floating action buttons,
sheets, popovers: glass. Dense lists, streaming logs, evidence/decision
cards, dashboards, tables: **content layer, glass-free.** Apple's exact
example (WWDC 219): making a table view Liquid Glass "would make it compete
with other elements and muddy the hierarchy. So keep it in the content layer
instead." Glass on content = the #1 way to wreck a cockpit UI.

## Adopt the native substrate (you get a lot for free)

- **Recompiling standard components against the iOS 26 SDK (Xcode 26) gives
  you Liquid Glass automatically** — bars, `TabView`, `NavigationStack`,
  toolbars, sheets, controls adopt the material and its light/dark adaptation
  with near-zero code. Custom/dense views still need explicit work.
- **Accessibility is free with the native material.** Reduced Transparency
  (frostier glass), Increased Contrast (near black/white + border), and
  Reduced Motion (kills elastic behavior) modify system glass automatically —
  ONLY if you use the native material, not a legacy `UIBlurEffect` hack. This
  is the strongest argument for the native substrate over a fully custom look.

## Restraint laws (mandated, not stylistic)

- **Delete custom backgrounds/borders that added "weight."** They're now
  unnecessary. Express hierarchy through **layout, grouping, and spacing**,
  not decoration.
- **Icons default to monochrome.** Reserve **tint for meaning** (a call to
  action / next step) — never decoration. Same rule governs tinted glass.
- **Use glass sparingly**, limited to the most important functional elements.
  Overuse distracts from content.

## Regular vs Clear — use Regular

Two variants only. **Regular** = adaptive, legible over any content, the
default. **Clear** = permanently transparent, no adaptive behavior, needs a
dimming layer, only for media-rich/bold/bright backdrops. **A dark, text-dense
app uses Regular and never Clear. Never mix the two.**

## Shape geometry: concentricity

Nest shapes by aligning radii around a shared center. Three types: **fixed**
(constant radius), **capsule** (radius = half height), **concentric** (radius
= parent radius − padding). SwiftUI ships `ConcentricRectangle` +
`.containerShape` (iOS 26). Corner radii are a rule now, not a vibe.

## Accessibility is part of world-class (concrete bars)

- Contrast: **WCAG AA — 4.5:1** for text ≤17pt, **3:1** for ≥18pt/bold. (APCA
  now cited alongside WCAG.)
- **Never encode state by color alone** — redundant shape/glyph/label.
  (Apple's "Differentiate Without Color Alone"; WCAG 1.4.1 Level A.) A
  per-engine or per-state hue with no glyph fails.
- Touch targets **44×44pt** default (28×28 min), ~12pt padding bezeled / ~24pt
  bezel-less.
- **Dynamic Type to ≥200%** without overlap or brutal truncation. Test at the
  accessibility sizes, not just default.

## The caveat — do not over-trust default translucency

Liquid Glass's DEFINITION is settled; its **default legibility is genuinely
contested.** There's a documented backlash, and Apple has been walking back
default translucency in point releases (26.1 opacity toggle; reduce-bright
effects; iOS 27 reporting cites raised default opacity). So: **design against
the Regular variant with strong content-layer separation** rather than leaning
on default translucency, and expect defaults to keep shifting. **Deployment
mismatch:** targeting iOS 18 but feeling native on 26 means glass renders only
on 26 — the design must **degrade gracefully** (solid, legible fallbacks).

## Where your brand lives: the content layer + Linear's restraint

The native chrome makes you feel current; **your identity is built in the
content layer.** The most transferable reference for a dense operator tool is
**Linear's 2026 refresh**: *"Don't compete for attention you haven't earned,"*
dimmed chrome, receding borders ("structure should be felt, not seen"),
softened contrast, fewer separators. Restraint IS the premium signal.

The excellence bar: the **2025 Apple Design Award** axes — Delight,
Inclusivity, Innovation, Interaction, Social Impact, Visuals.

## For the Agent OS product

The approved direction is Work / Canvas / Builds. Use
`docs/design/DESIGN_SYSTEM.md` and its authority order: the current reference
manifest, rendered references, shared tokens and CURRENT Figma frames.
The earlier Native Instrument / Editorial Console / Terminal alternatives
are historical research, not an unresolved design choice. This platform
guidance informs implementation within the approved design; it does not
reopen that design or make private memory a competing authority.

## Sources (primary)

- Adopting Liquid Glass — developer.apple.com/documentation/technologyoverviews/adopting-liquid-glass
- Liquid Glass overview — .../technologyoverviews/liquid-glass
- WWDC25 219 (Meet Liquid Glass), 356 (new design in SwiftUI), 323 (Build with Liquid Glass)
- HIG: Materials; Accessibility — developer.apple.com/design/human-interface-guidelines/
- `ConcentricRectangle` — developer.apple.com/documentation/SwiftUI/ConcentricRectangle
- 2025 Apple Design Awards — developer.apple.com/design/awards/2025/
- Linear design refresh (2026) — linear.app/now/behind-the-latest-design-refresh

## Ties

Implementation: `ios-swiftui-craft`. Product authority:
`docs/design/DESIGN_SYSTEM.md`. Cross-surface meaning and proportional proof:
`ui-surface-parity`. Use the approved frames for Agent OS composition changes;
the existing surface and release requirements determine device proof.
