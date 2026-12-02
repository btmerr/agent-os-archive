# World-class application builder design pipeline

**Research date:** 2026-07-22  
**Status:** Current research; not backlog authority. Only Ideas present in the live graph are queued work.
**Scope:** Product discovery, creative direction, design language, design systems,
component libraries, implementation, verification, release learning, and governance
for applications built through Agent OS.

## Executive conclusion

Agent OS already has a strong brief-to-runtime design workflow. Its product UI
skills require product framing, references, multiple visual directions, Figma
authority, a calibration slice, responsive implementation, state coverage, and
browser proof. The repository also has unusually detailed product and design
authority in `docs/design/DESIGN_SYSTEM.md` and the published
`docs/design/work-canvas-builds/` package.

What is missing is the complete operating system around that workflow:

1. evidence and research before generation;
2. explicit creative and brand direction rather than styling by inference;
3. one cross-platform design-language and token authority;
4. governed Figma and code component libraries;
5. proportional changed-control interaction proof plus applicable visual,
   accessibility, localization, performance, and device proof;
6. post-release learning and design-system health measurement.

A world-class builder is therefore not a better screen generator. It is a
closed evidence loop in which every transformation has an explicit authority
and an observable gate:

```text
evidence and product truth
  -> creative alternatives
  -> selected creative direction
  -> design language and tokens
  -> governed components
  -> permanent UI Atlas map
  -> calibration slice
  -> complete application
  -> interaction/accessibility/visual/performance proof
  -> release measurement and research
  -> revised evidence and product truth
```

The existing `build-product-ui` workflow should be extended, not replaced. Its
direction-generation and runtime-craft loop is sound. The work below surrounds
it with stronger inputs, reusable system authority, proof, and learning.

## Research method

This synthesis used four evidence classes:

- the live Agent OS repository, design authority, UI implementations, proof
  scripts, tests, and queued graph ideas;
- the local design-reference library and design doctrine;
- current first-party guidance from Design Council, GOV.UK, W3C/WAI, Figma,
  Storybook, USWDS, Carbon, Adobe Spectrum, Microsoft Fluent, Microsoft HAX,
  Google PAIR, web.dev, and OpenAI;
- current design-to-code research concerning visual fidelity and iterative
  execution feedback.

The result is an implementation backlog rather than a new waterfall process.
Every application build should pass the universal gates, while research depth
and platform-specific modules are selected by risk and application archetype.

## Current-state audit

### Strong existing foundations

- `docs/design/DESIGN_SYSTEM.md` defines the current Work / Builds / Library
  product model, vocabulary, interaction rules, responsive behavior,
  accessibility, and proof contract.
- `docs/design/work-canvas-builds/reference-manifest.json`, its exact reference
  images, tokens, and the Figma `· CURRENT` pages define the approved surface
  specifications and editable visual authority. `UX2_PROPOSAL.md` is retired.
- `build-product-ui` already requires product truth, references, three
  materially different directions, Figma authority, a calibration slice,
  responsive implementation, runtime states, accessibility, and browser proof.
- `frontend-quality-gate`, `generate-frontend-directions`,
  `evaluate-frontend-candidates`, and the native Apple and chart skills add
  useful specialized quality gates.
- iOS tokens are generated from the design-system authority by
  `tools/gen_ios_tokens.py`, with drift coverage in `tests/test_ios_theme.py`.
- iOS already has reusable theme components under
  `apps/ios/AgentOS/Theme/Components.swift`.
- Shared semantic surface parity is a repository invariant; interaction,
  visual, and device evidence is proportional to affected surfaces and risk.

### Material gaps

- Direct user evidence and research are not yet a mandatory or risk-routed
  input to every product-defining application build.
- Creative direction does not yet have a complete authority covering brand
  position, product personality, content, image-making, iconography, motion,
  sound, haptics, and deliberately rejected defaults.
- The currently resolved primary-workflow reference pack is provisional. The
  library audit found only two of six packs at the strongest first-wave level.
- Only iOS has generated design tokens. Web design values remain manually
  represented in `agentos/web/style.css`.
- The web UI is concentrated in `agentos/web/app.js` and
  `agentos/web/style.css`; it is not a documented, isolated component system.
- There is no Storybook or equivalent component workshop that renders every
  component, state, theme, breakpoint, and content extreme.
- There are no Figma Code Connect mappings. More importantly, Figma limits Code
  Connect to Organization and Enterprise plans, so it cannot be a dependency
  under the current Professional plan.
- Browser proof exists as useful but individual operator scripts. There is no
  universal component and application proof harness.
- Accessibility automation, manual assistive-technology proof, localization
  stress, visual regression, and performance budgets are not yet unified into
  the application-builder completion gate.
- Post-release outcomes and design-system adoption do not yet feed a durable
  application-builder evaluation loop.

## Pipeline requirements

The labels below are used throughout the backlog:

- **Core:** required for every meaningful application build.
- **Conditional:** activated by risk, platform, or product type.
- **Existing:** preserve or strengthen a capability already present.
- **Queued:** a corresponding graph idea already exists.
- **New:** requires a new graph idea when execution capacity is available.

### Stage 1 — Product truth and research

The builder must begin with observable product truth rather than aesthetic
inference. Mature discovery practice examines current behavior, needs,
constraints, analytics, support evidence, and excluded or underserved users
before committing to a solution. Research depth should be risk-routed: a small
known component change does not require a discovery program, while a novel,
high-risk, or accessibility-sensitive workflow does.

| ID | Task | Class | Completion evidence |
|---|---|---|---|
| AB-DESIGN-001 | Create the application-builder intake | Core / New | Every build identifies its archetype, users, primary job, objects/actions/states, desired outcome, platforms, constraints, sensitive actions, permissions, and success measures. |
| AB-DESIGN-002 | Add an evidence-routing gate | Core / New | Existing research, analytics, support evidence, and prior designs are inventoried; direct research is required for novel or high-risk work; unvalidated beliefs are labeled as hypotheses. |
| AB-DESIGN-003 | Create a content-and-data truth packet | Core / New | Builds receive real terminology, representative copy and ranges, long and malformed values, permissions, privacy constraints, empty/error fixtures, and prohibited claims. |
| AB-DESIGN-004 | Record assumptions as research questions | Core / New | Known, assumed, contradicted, and unanswered claims are distinguishable; unanswered questions return to the product backlog. |
| AB-DESIGN-005 | Inject the JIT corpus into planning and design execution | Core / Queued | Existing graph idea `01KY2PQ5W9FRHD25FY5S08NQCW` is delivered and design missions can cite retrieved doctrine and product truth. |
| AB-DESIGN-006 | Add a human-AI interaction branch | Conditional / New | AI features define capability disclosure, limits, uncertainty, feedback, correction, consequences, human override, and failure recovery before visual design. |

### Stage 2 — Creative direction

Creative direction is the product's authored point of view. It must shape
hierarchy, content, interaction, material, motion, and attention—not just color
and typography. References are evidence, not a collage to copy.

| ID | Task | Class | Completion evidence |
|---|---|---|---|
| AB-DESIGN-007 | Expand canonical reference packs by archetype and platform | Core / New | Fresh, rights-aware packs separately cover workflow/IA, visual craft, brand/content, motion/interaction, accessibility, mobile, dense, empty, error, and stress states. |
| AB-DESIGN-008 | Create the creative-direction brief | Core / New | Each product-defining build states positioning, personality, emotional and functional goals, visual/content/interaction theses, attention hierarchy, signature moves, and rejected defaults. |
| AB-DESIGN-009 | Preserve exactly three materially distinct directions | Core / Existing | The brief, data, state, and viewport remain frozen while hierarchy, composition, interaction model, density, and material language change. |
| AB-DESIGN-010 | Blindly evaluate directions before selection | Core / Existing | Wide, narrow, and stress-state candidates are compared pairwise for product truth, usability, differentiation, accessibility risk, responsiveness, and platform fit; the final product-defining choice is human-approved. |
| AB-DESIGN-011 | Define the asset language | Conditional / New | Iconography, illustration, photography, data visualization, motion, sound, and haptics have usage, licensing, provenance, generation, and accessibility rules. |
| AB-DESIGN-012 | Enforce design anti-fabrication | Core / Queued | Existing graph idea `01KY2YF2KTKGD4XT9SD99YGGJV` rejects invented objects, claims, metrics, permissions, and workflows. |

### Stage 3 — Design language and token authority

The design language must include visual primitives, semantic meaning, content,
motion, accessibility, and platform adaptation. Semantic parity is mandatory;
pixel identity across web and Apple platforms is not.

| ID | Task | Class | Completion evidence |
|---|---|---|---|
| AB-DESIGN-013 | Create one DTCG-compatible token authority | Core / New | Primitive, semantic, and component tokens cover color, typography, spacing, grid, borders, radii, elevation, z-order, opacity, focus, motion, and data visualization, with modes, descriptions, ownership, and deprecation metadata. |
| AB-DESIGN-014 | Generate platform token outputs | Core / New | CSS, SwiftUI, Figma variables, and future adapters are derived from one authority; CI fails on drift. |
| AB-DESIGN-015 | Define platform-adaptation rules | Core / New | Web, iPhone, iPad, and macOS guidance identifies native navigation, inputs, menus, sheets, focus, keyboard, pointer, touch, and responsive recomposition behavior. |
| AB-DESIGN-016 | Create the content design system | Core / New | Vocabulary, verb grammar, labels, titles, voice, contextual tone, destructive language, state copy, recovery copy, and claim language are documented and testable. |
| AB-DESIGN-017 | Encode accessibility foundations | Core / New | Focus, contrast, target size, non-color cues, reduced motion, text scaling, keyboard behavior, and input alternatives are part of token and component contracts. |
| AB-DESIGN-018 | Add localization and bidirectionality rules | Conditional / New | Pseudolocalization, text expansion, RTL, language metadata, locale formatting, pluralization, and truncation behavior are covered. |
| AB-DESIGN-019 | Build the Figma foundations library | Core / New | Native collections, modes, aliases, scopes, styles, grids, naming, code syntax, and documentation are implemented and screenshot-validated. |

### Stage 4 — Governed component library

A component is a small product spanning design, code, behavior,
accessibility, documentation, tests, and migration. A drawing in Figma or a
reusable function in code alone is not a completed component.

| ID | Task | Class | Completion evidence |
|---|---|---|---|
| AB-DESIGN-020 | Inventory and rationalize current components | Core / New | Web and Apple implementations are mapped into primitives, components, patterns, and compositions; duplicates, missing states, and semantic API mismatches are identified. |
| AB-DESIGN-021 | Establish a real web component architecture | Core / New | The monolithic renderer is decomposed into reusable components with explicit inputs, events, states, and accessibility contracts. |
| AB-DESIGN-022 | Maintain the permanent UI Atlas and isolated component workshop | Core / New | One repository-owned Map/Outline surface renders every component family, variant, state, composed view, device, and horizontal flow with stable IDs and direct links to Figma, code, applicable canonical Agent OS artifacts, and runtime proof. |
| AB-DESIGN-023 | Build the corresponding Figma component library | Core / New | Components use Auto Layout, variables, variants, component properties, documentation, and validated rendered screenshots rather than detached approximations. |
| AB-DESIGN-024 | Adopt a component definition of done | Core / New | Anatomy, API, intended use, variants, states, content, interaction, focus, accessibility, responsive/platform behavior, Figma, code, docs, tests, owner, version, and release notes are all present. |
| AB-DESIGN-025 | Add a component lifecycle | Core / New | Components progress through Draft, Preview candidate, Preview, Stable, and Deprecated with explicit evidence and migrations. |
| AB-DESIGN-026 | Define component admission criteria | Core / New | New components must be useful, distinct, usable, consistent, versatile, evidence-backed, and not merely local convenience wrappers. |
| AB-DESIGN-027 | Create Professional-plan design/code linkage | Core / New | Figma and code align on component, property, and token names; variable code syntax and exact node references support handoff without depending on Code Connect. |
| AB-DESIGN-028 | Add adoption and deprecation tooling | Core / New | Usage, overrides, duplicate implementations, detached Figma instances, obsolete APIs, migrations, and release notes are measurable. |

### Stage 5 — Build and proof

World-class proof is layered. Automated tests catch repeatable regressions;
human and device evaluation catch semantic, experiential, and assistive-
technology failures. Screenshot similarity alone is not a verdict.

| ID | Task | Class | Completion evidence |
|---|---|---|---|
| AB-DESIGN-029 | Preserve the calibration-slice gate | Core / Existing | One real primary workflow and one stress or failure state are compared across the selected direction, permanent UI Atlas, Figma authority, and runtime before full implementation. |
| AB-DESIGN-030 | Deliver proportional changed-control proof | Core / Active | Active Idea `01KYQ3MYC1E6K4WC85VYXTD48Z` inventories every added or materially changed control and maps its affected workflow, input/action, observed effect, resulting state, and applicable error or recovery behavior. Representative breakpoints and interaction/accessibility paths are risk-routed; omissions are explicit; copy-only and non-interactive styling changes avoid unrelated matrices. |
| AB-DESIGN-031 | Require the complete runtime state matrix | Core / New | Loading, empty, error, partial, denied, offline/reconnect, selected, overflow, destructive, recovery, latency, and live-update states work while preserving draft, focus, selection, expansion, filters, and scroll. |
| AB-DESIGN-032 | Add component-level visual regression | Core / New | Reviewed baselines exist by component, state, theme, platform, and viewport; diffs are evidence rather than the sole correctness signal. |
| AB-DESIGN-033 | Add layered accessibility proof | Core / New | Automated scans are combined with manual keyboard, focus, screen-reader naming, zoom, dynamic type, contrast, reduced-motion, and alternate-input checks against WCAG 2.2 AA or stronger. |
| AB-DESIGN-034 | Add component interaction tests | Core / New | Real-browser tests cover state transitions, events, validation, focus movement, recovery, and hard-to-reach states. |
| AB-DESIGN-035 | Add localization stress proof | Conditional / New | Pseudolocales, expansion, RTL, long names and paths, locale formats, and dynamic type are exercised. |
| AB-DESIGN-036 | Introduce performance budgets | Core / New | JavaScript, CSS, images, fonts, requests, rendering work, responsiveness, LCP, INP, and CLS have enforceable budgets; lab and field evidence are distinguished. |
| AB-DESIGN-037 | Deliver native compile and API-contract proof | Conditional / Queued | Existing idea `01KY2ZMVZJX3A50G2H29BYBEZ2` proves iOS compilation, captured contract decoding, visible failures, and parity. |
| AB-DESIGN-038 | Complete the web design-system migration | Core / Queued | Existing idea `01KXVWGJRF8ND0CSMR2MN27VY8` is reconciled with the latest UX/design authority before execution and delivered across web/mobile/native surfaces. |
| AB-DESIGN-039 | Require applicable device acceptance | Conditional / Existing | Deployed or physical-device proof is required for changed native/mobile surfaces, device-specific defects, mobile release boundaries, or stronger repository policy. Simulator and screenshot proof is labeled honestly; unrelated devices and modalities are not demanded. |
| AB-DESIGN-040 | Deliver an accessible graph equivalent and fresh proof | Conditional / Queued | Existing idea `01KY0R7GJ2QECZ5359YKD6KFXM` provides a non-visual equivalent and proof freshness. |
| AB-DESIGN-041 | Deliver first-class iPad interaction | Conditional / Queued | Existing idea `01KY2MQ9RK9YSGYVQXEK2J5BA1` delivers the iPad-specific UX rather than a scaled phone layout. |

### Stage 6 — Release learning and system governance

The builder is incomplete if quality is assessed only before release. Product
outcomes, support evidence, research, and system adoption must feed the next
design cycle.

| ID | Task | Class | Completion evidence |
|---|---|---|---|
| AB-DESIGN-042 | Instrument product outcomes | Core / New | Task success, completion time, errors, recovery, abandonment, support burden, accessibility problems, and performance are measured without substituting vanity engagement metrics. |
| AB-DESIGN-043 | Establish post-release research | Core / New | Analytics, support evidence, observed behavior, and direct research produce revised questions and backlog items. |
| AB-DESIGN-044 | Measure design-system health | Core / New | Component adoption, overrides, drift, duplicate implementations, deprecations, visual-regression churn, Figma usage, and cross-surface parity are visible. |
| AB-DESIGN-045 | Build a representative application-builder evaluation suite | Core / New | Frozen briefs across multiple archetypes and platforms are scored for functionality, truth, task usability, accessibility, responsiveness/platform fit, performance, visual craft, component reuse, and implementation churn. |
| AB-DESIGN-046 | Use multi-metric evaluation rather than a single benchmark | Core / Queued | Existing idea `01KY494C318HP63YW0085J848F` is reconciled with the application-builder evaluation basket; no single visual-similarity or aggregate score can hide a critical failure. |
| AB-DESIGN-047 | Create recurring design-system governance | Core / New | Principles, reference freshness, tokens, components, contributions, accessibility, adoption, deprecations, and platform changes receive versioned review and migration guidance. |

## Mandatory and conditional routing

Every meaningful application build should pass these universal gates:

1. product, content, and data truth;
2. evidence inventory and explicit hypotheses;
3. reference-backed creative direction;
4. reuse of the canonical design language and components;
5. a current permanent UI Atlas region connecting stable inventory IDs to
   Figma, code, canonical artifacts, and runtime proof;
6. calibration slice;
7. full runtime state coverage;
8. responsive interaction, accessibility, and visual proof;
9. outcome instrumentation or an explicit reason it is unavailable.

Conditional modules activate as follows:

| Condition | Additional module |
|---|---|
| Novel, high-risk, poorly understood, or accessibility-sensitive workflow | Direct user research and repeated prototype testing |
| AI capability | Human-AI capability, uncertainty, feedback, override, and recovery design |
| Meaningful visual or product-defining change | Three creative directions, Figma authority, and human selection |
| Native Apple surface | Platform adaptation, native compile/API proof, Dynamic Type, VoiceOver, real-device proof |
| Multiple locales or international audience | Localization, pseudolocale, RTL, and locale-format proof |
| Charts or dense analytical displays | Chart question/data-truth/accessibility quality gate |
| Released product | Field performance, product outcome measurement, live research, and system adoption tracking |

## Dependency order and execution tranches

These are ordered to create leverage and avoid building an impressive library
on weak product truth.

### Tranche 1 — Truth and evaluation

1. `AB-DESIGN-001` application-builder intake.
2. `AB-DESIGN-002` evidence routing.
3. `AB-DESIGN-003` content-and-data truth packet.
4. `AB-DESIGN-007` reference-library expansion.
5. `AB-DESIGN-045` representative builder evaluation suite.
6. Advance the already queued corpus injection and anti-fabrication ideas.

### Tranche 2 — Creative and language authority

1. `AB-DESIGN-008` creative-direction brief.
2. `AB-DESIGN-013` canonical token authority.
3. `AB-DESIGN-014` platform token generation.
4. `AB-DESIGN-015` platform adaptation.
5. `AB-DESIGN-016` content design system.
6. `AB-DESIGN-017` accessibility foundations.

### Tranche 3 — Component system

1. `AB-DESIGN-020` cross-surface component inventory.
2. `AB-DESIGN-021` web component architecture.
3. `AB-DESIGN-022` isolated component workshop.
4. `AB-DESIGN-023` Figma component library.
5. `AB-DESIGN-024` component definition of done.
6. `AB-DESIGN-025` lifecycle and `AB-DESIGN-028` adoption/deprecation.

### Tranche 4 — Proportional changed-control proof

1. Complete the active proportional changed-control proof Idea.
2. `AB-DESIGN-031` runtime state matrix.
3. `AB-DESIGN-032` visual regression.
4. `AB-DESIGN-033` accessibility proof.
5. `AB-DESIGN-034` component interaction tests.
6. `AB-DESIGN-036` performance budgets.

### Tranche 5 — Release learning and governance

1. `AB-DESIGN-042` outcome instrumentation.
2. `AB-DESIGN-043` post-release research.
3. `AB-DESIGN-044` design-system health.
4. `AB-DESIGN-046` multi-metric evaluation policy.
5. `AB-DESIGN-047` recurring governance.

Each graph mission should still respect the repository mission envelope: at
most six writable files, at most 1,200 changed lines, and one deliverable class.
The tranche lists are dependency groupings, not single-mission specifications.

## Queued graph work that must not be duplicated

| Idea | Existing graph ID | Relationship to this research |
|---|---|---|
| JIT corpus in Oracle and design mission runner | `01KY2PQ5W9FRHD25FY5S08NQCW` | `AB-DESIGN-005` |
| Design anti-fabrication gate | `01KY2YF2KTKGD4XT9SD99YGGJV` | `AB-DESIGN-012` |
| Proportional changed-control proof | `01KYQ3MYC1E6K4WC85VYXTD48Z` | `AB-DESIGN-030` |
| iOS compile and captured contract-decode proof | `01KY2ZMVZJX3A50G2H29BYBEZ2` | `AB-DESIGN-037` |
| Web cockpit design-system migration and parity | `01KXVWGJRF8ND0CSMR2MN27VY8` | `AB-DESIGN-038` |
| Accessible graph equivalent and proof freshness | `01KY0R7GJ2QECZ5359YKD6KFXM` | `AB-DESIGN-040` |
| First-class iPad UX2 surface | `01KY2MQ9RK9YSGYVQXEK2J5BA1` | `AB-DESIGN-041` |
| Multi-metric anti-benchmax evaluation policy | `01KY494C318HP63YW0085J848F` | `AB-DESIGN-046` |

## Definition of a world-class builder outcome

An application-builder run can claim world-class process quality only when:

- the implemented experience is traceable to real product, content, and data
  truth;
- the selected creative direction is intentionally differentiated and has
  survived comparison with credible alternatives;
- Figma and runtime use the same semantic language, tokens, and component
  model;
- the application behaves correctly across relevant states, input modes,
  breakpoints, platforms, locales, and assistive settings;
- automated proof and human/device proof agree;
- accessibility and performance are enforced constraints rather than cleanup;
- release outcomes and observed failures can change the next design cycle;
- the system becomes easier to reuse and maintain with every application,
  rather than accumulating one-off design and code.

## Important implementation decisions

### Do not require Figma Code Connect yet

The current Figma Professional plan supports components, variables, libraries,
prototypes, version history, and Dev Mode, but not Code Connect. Near-term
design/code parity should use identical names, token code syntax, exact node
references, Figma screenshots/context, and runtime proof. Reconsider a plan
upgrade only after the component library has enough real adoption to justify
it.

### Do not turn every build into a discovery program

Research must be risk-routed. The evidence inventory is universal; new direct
research is conditional. This keeps routine work fast without allowing novel
product decisions to masquerade as established truth.

### Do not use screenshot similarity as the quality score

Visual similarity can detect drift, but it can reward copied mistakes and miss
interaction, accessibility, truth, and platform-fit failures. The builder needs
a basket of functional, experiential, visual, and system-health evidence.

### Do not force pixel identity across platforms

The same product meaning and capability should survive across surfaces. Native
navigation, input, focus, density, and responsive composition should adapt to
the platform.

## Primary research sources

### Process and research

- Design Council, *Design methods for developing services*:
  <https://www.designcouncil.org.uk/fileadmin/uploads/dc/Documents/DesignCouncil_Design%20methods%20for%20developing%20services.pdf>
- GOV.UK, *User research in discovery*:
  <https://www.gov.uk/service-manual/user-research/user-research-in-discovery>
- GOV.UK, *Plan user research for your service*:
  <https://www.gov.uk/service-manual/user-research/plan-user-research-for-your-service>
- GOV.UK, *Making prototypes*:
  <https://www.gov.uk/service-manual/design/making-prototypes>
- GOV.UK, *User research in live*:
  <https://www.gov.uk/service-manual/user-research/user-research-in-live>

### Design language, systems, and components

- Design Tokens Community Group, stable token format 2025.10:
  <https://www.designtokens.org/tr/2025.10/format/>
- Figma, *Variables, collections, and modes*:
  <https://help.figma.com/hc/en-us/articles/14506821864087-Overview-of-variables-collections-and-modes>
- Figma, *Code Connect* and plan availability:
  <https://help.figma.com/hc/en-us/articles/23920389749655-Code-Connect>
- USWDS, *Design system maturity model*:
  <https://designsystem.digital.gov/maturity-model/>
- Carbon, *Component checklist*:
  <https://carbondesignsystem.com/contributing/component-checklist/>
- Carbon, *Product development lifecycle*:
  <https://carbondesignsystem.com/contributing/product-development-lifecycle/>
- GOV.UK, *Component contribution criteria*:
  <https://design-system.service.gov.uk/community/contribution-criteria/>
- Adobe Spectrum, *Voice and tone*:
  <https://spectrum.adobe.com/page/voice-and-tone/>
- Microsoft Fluent, design principles, tokens, and motion:
  <https://fluent2.microsoft.design/design-principles>
  <https://fluent2.microsoft.design/design-tokens>
  <https://fluent2.microsoft.design/motion>

### Implementation and proof

- OpenAI, *Building frontend UIs with Codex and Figma*:
  <https://developers.openai.com/blog/building-frontend-uis-with-codex-and-figma>
- OpenAI, *Designing delightful frontends with GPT-5.4*:
  <https://developers.openai.com/blog/designing-delightful-frontends-with-gpt-5-4>
- Storybook, visual, interaction, and accessibility testing:
  <https://storybook.js.org/docs/writing-tests/visual-testing/>
  <https://storybook.js.org/docs/9/writing-tests/interaction-testing>
  <https://storybook.js.org/docs/writing-tests/accessibility-testing>
- W3C WAI, WCAG 2.2 additions and evaluation guidance:
  <https://www.w3.org/WAI/standards-guidelines/wcag/new-in-22/>
  <https://www.w3.org/WAI/test-evaluate/>
- W3C, internationalization techniques:
  <https://www.w3.org/International/techniques/authoring-html>
- web.dev, performance budgets and LCP:
  <https://web.dev/articles/your-first-performance-budget>
  <https://web.dev/articles/optimize-lcp>
- Microsoft HAX Toolkit:
  <https://www.microsoft.com/en-us/haxtoolkit/>
- Google PAIR, *People + AI Guidebook*:
  <https://pair.withgoogle.com/guidebook-v2/>

### Design-to-code evaluation

- *Design2Code: How Far Are We From Automating Front-End Engineering?*:
  <https://arxiv.org/abs/2403.03163>
- *1D-Bench: A Benchmark for Iterative Visual Design-to-Code*:
  <https://arxiv.org/abs/2602.18548>

## Resume instructions

When implementation capacity is available:

1. Read this brief, `docs/design/DESIGN_SYSTEM.md`,
   `docs/design/work-canvas-builds/reference-manifest.json`, the applicable
   exact reference images, and the current graph state.
2. Re-run `python3 tools/mcpcall.py list_queued_ideas` so completed, retired, or
   superseded ideas are not duplicated.
3. Start with Tranche 1 and author each bounded graph idea using the
   `agentos-spec-authoring` skill.
4. Treat the stable `AB-DESIGN-*` identifiers as research-backlog identifiers,
   not graph node IDs.
5. Do not submit all tasks as one mission. Preserve the repository's mission
   envelope and one-deliverable-class rule.
6. Update this document only when new research changes the backlog or when a
   durable graph ID replaces a planned reference.
