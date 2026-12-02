# World-class native iOS product design & implementation (iOS 26 / Liquid Glass era)

Status: historical research input. Current product and visual authority lives
in `docs/design/DESIGN_SYSTEM.md` and
`docs/design/work-canvas-builds/reference-manifest.json`.

Deep-research report, 2026-07-19. Method: 6 search angles → 30 sources fetched
→ 139 claims extracted → **25 verified via 3-vote adversarial checking (25
confirmed, 0 refuted, 0 unverified)**. 113 agents. This is the source-of-truth
behind the skills `ios-liquid-glass-design` and `ios-swiftui-craft`.

**Scope/context:** a premium redesign of the Agent OS native SwiftUI app — a
dark-first, data-dense operational "cockpit" for monitoring/steering autonomous
coding agents (attention/approval queue, live mission logs, evidence/decision
cards, per-engine dashboards, graph explorer). The prior monospace "instrument"
aesthetic is scaffolding and can be discarded (see memory
`design-world-class-pivot`).

## Executive summary

World-class iOS design in the iOS 26 era is organized around **Liquid Glass** —
Apple's new adaptive material that forms a distinct functional layer of controls
and navigation floating above content. Verified guidance is strikingly
consistent: **adopt the native substrate** (you get the material, its light/dark
adaptation, and its accessibility behaviors largely for free by recompiling
standard components with Xcode 26), **but apply it with restraint.** For a
data-dense cockpit specifically, Apple's directive is decisive: **glass only on
the navigation/control layer; dense content stays in the content layer**, where
glass would compete and hurt legibility. Hierarchy comes from **layout,
grouping, and concentric geometry, not decoration** (custom backgrounds/borders
deprecated; icons monochrome; tint = meaning). The bar is set by the 2025 Apple
Design Award axes and by pro tools like **Linear**, whose 2026 refresh models
the restraint a dense operator UI needs. On implementation: the **Observation
framework** over legacy ObservableObject, custom glass via
`.glassEffect()`/`GlassEffectContainer` (kept off lists), APNs-driven Live
Activities bounded by a per-hour budget, and **accessibility as craft**.

## Verified findings

### Design

1. **Liquid Glass defined.** A new dynamic material (iOS/iPadOS/macOS Tahoe/
   watchOS/tvOS 26, WWDC 2025) combining glass optics with fluidity; a distinct
   functional layer for controls/navigation above content that adapts (incl.
   light/dark) to what's beneath. *[adopting-liquid-glass; liquid-glass; WWDC25
   323; Apple Newsroom]* — 3-0.

2. **MOST ACTIONABLE — glass is nav-layer only, never content.** "Best reserved
   for the navigation layer that floats above the content." Making a table/list
   glass "would make it compete… and muddy the hierarchy. So keep it in the
   content layer instead." Controls sit on a system material, not directly on
   content; scroll-edge effects are functional, only where floating UI exists.
   *[WWDC25 219, 356; HIG Materials]* — 3-0.

3. **You get glass for free by recompiling.** Standard SwiftUI/UIKit/AppKit
   components (bars, sheets, popovers, controls, `NavigationStack`, `TabView`,
   toolbars) adopt the material automatically when built against the iOS 26 SDK
   (Xcode 26). App-wide by default. Custom/dense views need explicit work.
   *[adopting-liquid-glass; WWDC25 323; Donny Wals]* — 3-0.

4. **Restraint is mandated.** Use custom glass sparingly, on the most important
   functional elements only. Remove custom backgrounds/borders once added for
   "weight" — express hierarchy via layout/grouping. Icons default monochrome;
   tint conveys meaning (CTA/next step), never decoration. *[adopting-liquid-
   glass; WWDC25 356, 323]* — 3-0.

5. **Regular vs Clear — use Regular.** Regular = adaptive, legible over any
   content, default. Clear = permanently transparent, no adaptive behavior,
   needs a dimming layer, only for media-rich/bold/bright backdrops. Dark
   text-dense app → Regular; Clear contraindicated; never mix. *[WWDC25 219]* —
   3-0.

6. **Accessibility for free with the native material.** Reduced Transparency,
   Increased Contrast, and Reduced Motion automatically modify system glass with
   zero per-app code — only if you use the native material (not a legacy
   `UIBlurEffect`). Strong argument for the native substrate. *[WWDC25 219]* —
   3-0.

7. **Concentric shape geometry.** Nest shapes by aligning radii around a shared
   center. Three types: fixed (constant radius), capsule (half height),
   concentric (parent radius − padding). Shipping API: `ConcentricRectangle` +
   `.containerShape` (iOS 26). *[WWDC25 356; ConcentricRectangle docs]* — 3-0.

8. **Custom glass in code.** `.glassEffect()` (Regular, capsule default,
   auto-vibrant legible text). Wrap adjacent glass in `GlassEffectContainer` —
   *glass can't sample glass*, so a shared sampling region is required for
   consistency. **GPU-heavy → avoid in lists / high-frequency scroll.** *[WWDC25
   323; conorluddy/LiquidGlassReference]* — 3-0.

9. **The excellence roster.** 2025 Apple Design Awards judged six axes —
   Delight, Inclusivity, Innovation, Interaction, Social Impact, Visuals.
   Winners (Balatro, Watch Duty, Play, DREDGE, Infinity Nikki, Feather,
   Speechify) are a sanctioned exemplar list (game/consumer-skewed). *[developer.
   apple.com/design/awards/2025]* — 3-0.

10. **Linear = the transferable operator reference.** 2026 refresh governed by
    explicit restraint: "Don't compete for attention you haven't earned"; not
    every element carries equal weight → dimmed sidebar so working content takes
    precedence; structural chrome (borders/separators) recedes ("structure
    should be felt, not seen"), softened contrast, fewer separators. Linear
    self-describes as "information-dense." *[linear.app/now/behind-the-latest-
    design-refresh; LogRocket; 925studios]* — 3-0.

### Implementation

11. **Observation over ObservableObject.** `@Observable` re-renders a view only
    when a property its body reads directly changes; `ObservableObject`
    re-renders on any `@Published` change even unread ones — a real win for
    dense/streaming views. Migration: `@StateObject`→`@State`;
    `@EnvironmentObject`→`@Environment(Type.self)`; `@ObservedObject`→plain
    property, or `@Bindable` when a binding is needed. *[Apple migration doc;
    WWDC23 Observation; Use Your Loaf / Donny Wals / tanaschita]* — 3-0.

12. **Live Activities are rate-budgeted.** Remotely-updated activities at
    `apns-priority 10` (default) count against a system **hourly budget** and are
    throttled past it; `apns-priority 5` is exempt but opportunistic/delayed.
    `NSSupportsLiveActivitiesFrequentUpdates` raises the budget. → suits
    milestone/state-change status, not high-frequency streaming. *[ActivityKit
    push docs; WWDC23 10185; Apple forums]* — 2-1 (dissent only on undocumented
    exact numbers).

13. **Accessibility bars (checkable).** Contrast WCAG AA — 4.5:1 (≤17pt), 3:1
    (≥18pt/bold), APCA cited alongside. Never encode state by color alone
    (redundant shape/glyph; App Store "Differentiate Without Color Alone"; WCAG
    1.4.1 Level A). Touch targets 44×44pt (28×28 min), ~12pt bezeled / ~24pt
    bezel-less padding. Dynamic Type ≥200% without overlap/severe truncation.
    *[HIG Accessibility; App Store Connect criteria; W3C WCAG]* — 3-0 on
    contrast/Dynamic Type, 2-1 on color-only/spacing (peripheral qualifiers).

## Caveats

- **Time-sensitivity is the biggest caveat.** Liquid Glass shipped mid-2025 and
  is under active revision — documented legibility backlash; Apple walking back
  DEFAULT translucency in point releases (26.1 opacity toggle; reported 26.4
  "Reduce Bright Effects"; iOS 27 reporting cites default opacity raised
  ~40%→60%, Reduce Transparency surfaced in onboarding). The material's
  definition/mechanisms are settled; its **default legibility is genuinely
  contested.** Design against **Regular + strong content-layer separation**, not
  default translucency; expect defaults to keep shifting.
- **Deployment-target mismatch.** App targets iOS 18 but should feel native on
  26; automatic glass requires the iOS 26 SDK and renders only on 26 — design
  must degrade gracefully with solid, legible fallbacks.
- **Fetch tooling.** Several Apple pages are JS-rendered; some verifications used
  JSON backing endpoints / WWDC transcripts / independent corroboration.
  Distinctive quotes were cross-checked across sources.
- **Secondary sources** (Donny Wals, Use Your Loaf, tanaschita, LogRocket,
  MacStories, etc.) corroborate but carry no finding alone.

## Open questions (for the design pass, not resolved by research)

1. **Specific pro/operator reference apps** beyond Linear (Raycast, GitHub,
   Vercel/observability, Ivory, Things, Bear) — need dissection for transferable
   moves in dense lists, streaming, and approval queues.
2. **Typography direction** — whether a monospace / dual type system reads as
   premium vs. a crutch is unresolved and central to the cockpit's identity.
3. **Real-time transport & persistence** — poll vs SSE vs WebSocket vs silent
   push; Keychain; SwiftData vs alternatives; large-list perf — not verified;
   decide deliberately (guidance in `ios-swiftui-craft`).
4. **Craft layer** — iOS 26 app icon (Icon Composer; layered Light/Dark/Tinted/
   Clear modes), onboarding, custom transitions — touched only incidentally.

## Candidate design directions (synthesis → feeds build-product-ui)

- **A — Native Instrument (recommended spine):** native Regular-glass chrome;
  identity in the content layer with Linear-grade restraint — refined dark
  palette, ONE reserved accent for "needs you," monospace only where semantic,
  motion + haptics on state transitions.
- **B — Editorial Console:** same native chrome, brand-forward content — larger
  type scale, data-viz as craft.
- **C — Terminal, Elevated:** monospace-led identity done as PREMIUM (real dual
  type system + refined palette + native chrome), not scaffolding.

**Recommendation:** lock **A as the structural spine** (free polish + free
accessibility + always-native); settle the content identity (B vs C lean) with
real comps on-device via `build-product-ui`. Brian's phone is the acceptance
gate.

## Primary sources

- developer.apple.com/documentation/technologyoverviews/adopting-liquid-glass
- developer.apple.com/documentation/technologyoverviews/liquid-glass
- WWDC25 219, 356, 323; WWDC23 Observation, session 10185
- developer.apple.com/design/human-interface-guidelines/ (Materials, Accessibility)
- developer.apple.com/documentation/SwiftUI/ConcentricRectangle
- developer.apple.com/documentation/SwiftUI/Migrating-from-the-observable-object-protocol-to-the-observable-macro
- developer.apple.com/documentation/activitykit/starting-and-updating-live-activities-with-activitykit-push-notifications
- developer.apple.com/documentation/usernotifications/establishing-a-token-based-connection-to-apns
- developer.apple.com/design/awards/2025/
- linear.app/now/behind-the-latest-design-refresh
