# iOS product surface — retired branch-recovery handoff

Status: **retired**

This file is historical evidence. Its branch names and Work / Backlog /
History tab model are superseded. `main` is the only source authority. Current
iPhone and iPad work follows `docs/design/DESIGN_SYSTEM.md`,
`docs/design/work-canvas-builds/README.md`, its reference manifest, and the
current SwiftUI implementation. Do not use the instructions below to start
new work.

## Historical source-of-truth record

Until this recovery lands, `codex/ios-authoritative-reconcile` is the only
authoritative iOS integration branch. After it lands, `main` is authoritative.
Do not start iOS work from a branch selected by recency or buildability alone.
Before changing or installing the app, verify that the source contains:

- the native three-tab shell: Work, Backlog, History;
- no `GraphView.swift` or `SystemView.swift`;
- the project selector and Settings gear in the Work navigation bar;
- focused Brain access, Needs You decisions and draft outcomes, active missions,
  complete History, and Connection / Throughput / Brain settings.

The retired branches `codex/restore-newer-ios-device`,
`codex/ios-mission-pagination`, and `codex/ios-project-focus` are component
lineages, not valid install sources. Their reusable work is reconciled here.

## Objective
Kill the monospace-terminal aesthetic + the broken chrome on Brian's phone.
Rebuild in the product language (the iPad comp: SF for prose, mono ONLY for
machine values, native chrome + Liquid Glass, Linear-grade restraint, ONE
reserved amber). Brian's iPhone is the acceptance gate.

## Why (device evidence 2026-07-21, real screenshots)
- Nav bar CUT OFF both sides ("K (8) ][ BACKLOG ][ HISTORY ][ GRAPH ][ SY") —
  the hand-rolled monospace `InstrumentTabBar` (5 bracket tabs, fixedSize)
  overflows screen width. A NATIVE tab bar never overflows + gets Liquid Glass
  + safe-area for free.
- Whole app is mono `grid.*` fonts + terminal boxes → reads as a broken
  terminal on a phone. Brian: "stupid fucking terminal design."
- Data bugs (filed 01KY321D6W, server-side, pipeline): /burn 404, /doctor 8s,
  /missions 96KB→device fetch flakes, GRAPH WebView selector drift.

## Design authority
- Skill `ios-liquid-glass-design`: Direction A = native Regular-glass chrome
  (tab bar / nav bar / sheets = glass; CONTENT stays glass-free), identity in
  content layer, monochrome icons, tint=meaning (the one amber), delete custom
  bg/borders, hierarchy via layout+spacing. Regular glass never Clear.
- Foundation ALREADY GOOD: `DSType` (Theme/Tokens.swift, GENERATED) has the
  dual voice — question/narrative/caption = SF (proportional), identifier/
  command/stage/receipt/evidence = mono. Colors sound (bg/ink/inkDim/line/
  amber/green/red). DO NOT hand-edit Tokens.swift (test_ios_theme.py regens);
  change screens to USE DSType instead of the mono `grid.*` fonts.
- North star: corpus/design/ipad/ipad-app-comp.html (adapt landscape→iPhone).

## Milestones
1. [DONE 2026-07-21] Native chrome: RootTabView → native `TabView`/`Tab` bottom
   bar (SF Symbols + sentence labels + native badge). InstrumentTabBar deleted.
   Cut-off nav FIXED — sim-verified, installed on woopsies.
2. [DONE 2026-07-21] Components.swift rewritten to product language (rounded
   cards, soft tinted state pills, product buttons commit/destructive/neutral,
   SF section headers/pack labels, red-tint error banner) — all APIs preserved.
   Work screen: native large title, SF question/prose (promises, whyNow,
   admission, ignored), mono kept for IDs/paths/commands, filled primary action.
   Sim-verified populated + installed on woopsies. HUGE jump from terminal.
3. [DONE 2026-07-25] Remove the broken Graph and undesigned System tabs.
   Settings lives behind the Work navigation bar gear.
4. [DONE 2026-07-25] Reconcile mission history, waiting actions, draft outcomes,
   project focus, Brain conversation and authorization linkage, and focused
   Connection / Throughput / Brain settings onto the redesigned shell.
4b. [DONE 2026-07-25] Product-language restyle of the reconciled screens:
   Settings, Brain, and the Work Director/project rows drop the mono `grid.*`
   prose, bracket `[ … ]` buttons, and square stroke boxes for SF prose,
   product controls, and rounded surfaces (mono kept for machine values:
   URL/token fields, repo slugs, action receipts). Compile-verified; sim/
   device proof pending with milestone 6.
5. [ ] MissionDetail + DecisionCard evidence detail in product language
   (History's mono rows belong here too); disclosure rows ("what this card
   means") → SF chevrons.
6. Proof each on device (build → devicectl install woopsies
   4DA7967B-023C-5261-947F-5EAFC3D816CA) + sim (BFE64185).

## Guardrails
- Preserve working data wiring in AppStore/APIClient while extending explicit
  product capabilities.
- Keep `test_ios_theme.py` and `test_ios_contract.py` aligned with this
  authoritative shell; never preserve assertions for deleted product surfaces.
- Suite stays green; do not hand-edit Tokens.swift or its generator output.
- ui-surface-parity: this becomes the new authority; web/other surfaces follow
  (the queued web-2.0 migration). Note divergence, don't silently fork.
- Target iOS 18, native on 26 → degrade gracefully (solid fallbacks).

## Next action

Review the authoritative Atlas artifact
`Native iPhone · Authoritative Work`, compile, then capture runtime/device proof
before installing. Begin subsequent iOS work from `main` after this branch lands.
