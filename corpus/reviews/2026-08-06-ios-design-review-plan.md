# iOS app design review → implementation plan

Status: **retired historical review**

Current iPhone/iPad authority is `docs/design/DESIGN_SYSTEM.md` plus the
Work / Canvas / Builds reference manifest. Do not recover tasks from this
point-in-time plan.

Date: 2026-08-06.
Provenance: live simulator walkthrough of the shipped native app (iPhone 17
Pro simulator, production data via loopback, light + dark appearance,
default + accessibility Dynamic Type). Every surface visited: Work
list/detail/Canvas, Builds list/detail, Intent trace, Library, Operator hub
(Operations, Brain), Settings, New Work sheet.
Companions: `docs/design/work-canvas-builds/` (product design authority),
`docs/design/DESIGN_SYSTEM.md` (transitional native token appendix),
`.claude/skills/ui-surface-parity/SKILL.md` (parity contract),
`.claude/skills/ios-liquid-glass-design/SKILL.md` (platform doctrine),
memory `design-world-class-pivot` (direction A spine decision).

## Verdict

The app is structurally correct — native `TabView`, real Work / Builds /
Library IA, honest state copy — but it is a wireframe wearing production
clothes. Three families of defect:

1. **Information design not done.** Titles truncate everywhere including on
   their own detail screens; one string renders up to four times per screen;
   lists are undifferentiated text blocks; the agents, costs, and progress
   that make the product interesting are invisible.
2. **Vocabulary leaks and drifts.** Graph ledger-speak ("A delivered change
   is recorded"), raw ULIDs and mission ids in consumer prose, three casing
   conventions, and the same object showing four different state words
   across four surfaces in ten minutes.
3. **No sensory layer.** Zero haptics, zero motion, flat dark mode whose
   cards are invisible against the ground, dead empty screens.

## Findings register

Class key — DATA: needs a server/projection contract change. PARITY:
shared-semantic change that must move across web + iOS + push together per
`ui-surface-parity`. IOS: iOS-only presentation. COPY: wording/casing only.

| id | finding (evidence seen live) | class |
|----|------------------------------|-------|
| F1 | Names unreadable: titles ellipsize in list rows, detail heroes, Build cards, Library rows — at every type size | DATA |
| F2 | Same string rendered 3–4× per screen (Work detail, Canvas repeat; Intent trace prints two identical paragraphs then says "wording is unchanged") | IOS |
| F3 | Needs-you invisible: "Needs you" row led to a detail with no decision card/CTA; Builds tab badge never appeared; episode resolved silently | PARITY |
| F4 | State vocabulary drift: "Needs you" → "Building" → "Ready to review" (green) → "Finished"/"recorded as merged"; "Not Recorded" vs "Not recorded"; reviewer actor ambiguous | PARITY |
| F5 | Engines invisible: no engine identity, elapsed time, or reviewer credit anywhere in the consumer app | DATA |
| F6 | No visual state: Building looks like a dead Note; Progress is flat text rows; Proof has no rollup ("5 of 7 confirmed") | IOS |
| F7 | Passive ledger voice in consumer copy ("3 changed files were recorded for checks", "Unresolved risk — Not Recorded") | COPY |
| F8 | Internals leak: ULIDs in prose, "(QJ4AJX4P, owner-approved requeue idea )" inside titles, "MISSIONS · LOADED 21 OF 196", repo caption on every row | DATA |
| F9 | Three design languages fighting (consumer soft-cards vs Operator caps/pills/mono vs Settings mix); red **Failed** pill means "Brain feature off"; Operator hidden behind unlabeled "…" | IOS |
| F10 | Dark mode flat: surface `#10140F` indistinguishable from ground `#0B0E0C`; hairlines vanish; light mode reads generic-template | IOS |
| F11 | Zero juice: no haptics anywhere, no motion; states swap strings on next poll | IOS |
| F12 | Dead space: Brain 90% void; Operations ⅔ empty; New Work two lonely fields; scoreboard data shown nowhere | IOS |
| F13 | Library is a log dump: per-mission Decision/Knowledge/What-we-learned trio, flat chronological, identical truncated titles | DATA |
| F14 | Nav nits: Canvas on iPhone is a dead end; tab re-tap doesn't pop to root; 4-line hero slides under nav blur; "Project → Repository" term mix | IOS |

## Architecture decisions the plan rests on

Named per the house rule: the real fix and the shortcut, explicitly.

- **D1 — display names are server-derived, once.** Add a deterministic
  `display_name` (≤ ~64 chars, cut at first colon/clause boundary, never
  mid-word, trailing parenthetical ids stripped) computed by ONE shared
  helper used by `work_product.py`, `build_product.py`,
  `library_product.py`, exposed on the agent API. Clients render it and
  stop truncating; the full spec sentence remains as body text.
  *Shortcut rejected:* per-client string munging (three clients, guaranteed
  drift, still wrong in push copy).
- **D2 — state vocabulary is data, not convention.** One canonical table
  for the six Build states (+ needs-you overlay): exact label, tone
  (green/amber/red/neutral), glyph role, and actor phrase ("Waiting for
  you" vs "Waiting for <engine>'s review" — derived from the recorded
  lane). Served in the projection payload; a drift gate generates/diffs the
  iOS string table the way `tools/gen_ios_tokens.py` +
  `tests/test_ios_theme.py` pin theme tokens.
  *Shortcut rejected:* another copy-audit pass; it decays (this review IS
  the evidence — the casing drift already happened).
- **D3 — needs-you = the existing attention contract.** iOS adopts the
  semantic notification/episode contract (`agentos/attention.py`,
  contract_version 1) and the `needs_you` projection truth; no parallel
  client-side notion. A closed episode removes the card, never invents
  state (the 27d44c8 rule).
- **D4 — engine identity becomes first-class display data.**
  `build_product.py` already computes `engine_mix` /
  `execution_engine` / `reviewer_engine` internally (~line 471); promote
  them (plus stage timestamps already in the timeline) to top-level
  projection fields consumed by all surfaces.
- **D5 — visual identity is direction A, executed through the authority.**
  Native Regular-glass chrome; identity in the content layer with
  Linear-grade restraint; ONE reserved amber for needs-you; mono only
  where semantic. Token changes flow ONLY through the
  `DESIGN_SYSTEM.md` native appendix → `tools/gen_ios_tokens.py` →
  `tests/test_ios_theme.py`; restyle slices require comps first
  (`build-product-ui` process; codex owns direction per PRs #214–#257).
- **D6 — copy has two registered voices.** Consumer surfaces: active
  voice, named actors, outcomes ("Checks passed on 3 files", "Merged into
  main"). Operator layer: ledger voice is legitimate there. The voice
  guide lands in the design authority; state/action copy is part of the
  D2 table so it is mechanically pinned where possible.

## Phases and slices

Every slice respects the mission envelope (≤6 writable files, ≤1200 diff
lines, one deliverable class). Server-contract slices land before their
client-adoption slices; each slice is independently shippable; no compat
layers — clients flip to new fields in their own slice and the old
rendering path is deleted in the same change (build → flip → delete).

### Phase 0 — quick wins + decisions (no design gate)

- **S0 · Copy/casing quick wins (IOS+COPY; F9, F14 parts).**
  "Brain off" stops rendering as a red **Failed** pill (disabled ≠ failed);
  "Not Recorded" → sentence case everywhere; "Project"/"Repository" picker
  uses one term; tab re-tap pops to root. Files: `BrainView.swift` /
  `ConsumerViews.swift` / `RootTabView.swift` region. Proof: before/after
  simulator screenshots per changed control.
- **S0d · Owner/design decisions to record** (blocking later slices, zero
  code): (a) Canvas on compact — hide vs read-only thumbnail (gates S12);
  (b) D1 derivation rule sign-off; (c) D2 exact state copy table sign-off;
  (d) dark elevation direction — strokes vs lighter surfaces (gates S8).

### Phase 1 — what the app is

- **S1 · `display_name` server field (DATA; F1, F8).** Shared helper +
  adoption in the three product projections + agent API exposure + unit
  tests over ugly real titles (parenthetical ULIDs, colon-less sentences).
  Note: `docs/AGENT_API.md` table update in the same change
  (`tests/test_docs_consistency.py` will enforce).
- **S2 · iOS adopts display names (IOS; F1, F8).** Lists, detail heroes,
  Build cards, Library rows render `display_name`; full sentence becomes
  wrapping body text on detail; delete every `lineLimit`-truncation of
  titles; strip repo caption when a single repository dominates the list
  (move to a filter chip). Web adoption is its own sibling slice (S2w) if
  web still truncates after S1.
- **S3 · Needs-you flow on iOS (PARITY; F3).** Pinned **Needs you**
  section at the top of Builds fed by `needs_you` truth; rows deep-link to
  the decision surface (same target as `agentos://decision/<id>`); tab
  badge verified against open episodes; anything amber is answerable on
  the screen it opens. Parity check: web Needs-you and push deep links
  already exist — this is iOS catching up to the shared contract.
- **S4 · State vocabulary single-sourcing (PARITY+DATA; F4).** Implement
  D2: canonical table server-side, projection carries it, generated iOS
  string/glyph table with a drift test, web consumes the same table.
  Includes the reviewer-actor phrase ("Waiting for you" vs "Waiting for
  codex's review") derived from the recorded lane, and retires the green
  "Ready to review" ambiguity (needs-you states are amber by definition).

### Phase 2 — how it feels

- **S5 · Engine identity exposure (DATA; F5).** Implement D4: promote
  execution/reviewer engine + stage timing to projection fields;
  `docs/AGENT_API.md` update; tests.
- **S6 · Engine identity + liveness on iOS (IOS; F5, F6 part).** Engine
  monogram/wordmark on Build rows and detail ("codex is building · 4m"),
  reviewer credit on Proof; elapsed time on the active stage.
- **S7 · Stage stepper + Proof rollup (IOS; F6).** Compact stepper
  (Spec → Build → Check → Review → Deliver → Merge → Deploy) on Build rows
  and detail, active-stage pulse, Progress rendered as a real timeline,
  Proof header rollup ("5 of 7 confirmed"). Data already exists in the
  projection timeline — presentation-only.
- **S8 · Dark/light elevation + type discipline (IOS; F9, F10).** Token
  revision through the authority pipeline (D5): dark surface/stroke
  separation, kicker-case rules (one convention), mono reserved for
  ids/commands/receipts, criterion commands rendered in evidence style,
  Operator hub restyled as a deliberate instrument mode of the same
  system. **Gate:** comps approved via `build-product-ui` before
  implementation; codex owns direction.
- **S9 · Juice pass (IOS; F11).** Haptics + motion at state boundaries
  only: merge-landed moment (checkmark draw + success haptic + brief green
  sweep), decision-committed feedback, Building-row breathing pulse,
  `contentTransition(.numericText)` on counts/relative times,
  pull-to-refresh acknowledgment. Honors Reduce Motion. Proof per the
  parity skill's control-inventory rule (each added interaction: control →
  input → observed effect → resulting state).

### Phase 3 — coherence and polish

- **S10 · Copy voice pass (COPY/PARITY; F7, F8 residue).** Voice guide in
  the design authority (D6); rewrite consumer strings to active voice with
  actors; scrub remaining ULIDs/ids from prose into chips/detail rows;
  Operations header loses "LOADED 21 OF 196" diagnostics. Push
  notification copy moves in the same batch (shared semantic).
- **S11 · Library becomes a library (DATA; F13).** `library_product.py`
  groups the per-mission Decision/Knowledge/What-we-learned trio into one
  outcome entry with facets; "What we learned" surfaces the lesson
  sentence, not the mission title; clients adopt (iOS slice + web slice).
- **S12 · Operations overview + New Work upgrade (IOS; F12).** Operations
  gets a real overview card (running / needs-you / merged-today / deploy
  state — `/api/agent/v1/scoreboard` already exists, no server work);
  New Work sheet gains queued/recent idea suggestions
  (`list_queued_ideas`) and a first-class dictation affordance; Brain
  empty state collapses to one card. Canvas-on-compact per S0d decision;
  hero-title collapse fixed (short `display_name` from S2 mostly resolves
  it).

## Mission mapping (queue-ready titles)

Final spec texts go through `.claude/skills/agentos-spec-authoring/SKILL.md`
before submission; these are the one-line intents:

1. S0: "iOS quick wins: Brain-off pill is not Failed, casing/terminology
   normalization, tab re-tap pops to root"
2. S1: "display_name: one server-side derivation for Work/Build/Library
   titles, exposed on the agent API"
3. S2: "iOS renders display_name everywhere; detail screens never truncate
   their subject; repo caption becomes a filter"
4. S3: "iOS Needs-you: pinned Builds section + decision deep-links + badge
   truthfulness from attention episodes"
5. S4: "State vocabulary as data: canonical six-state table served by
   projections, generated iOS strings, drift-gated"
6. S5: "Projections expose execution/reviewer engine and stage timing as
   display fields"
7. S6: "iOS shows who is working: engine identity, live elapsed time,
   reviewer credit"
8. S7: "Build stage stepper, timeline Progress, Proof rollup on iOS"
9. S8: "Dark/light elevation + type discipline token revision (comps
   first)"
10. S9: "iOS juice pass: haptics and motion at state boundaries"
11. S10: "Consumer copy voice pass: active voice, named actors, no ledger
    speak, no raw ids in prose"
12. S11: "Library outcome grouping in library_product + client adoption"
13. S12: "Operations overview card, New Work suggestions + dictation,
    Canvas-on-compact decision"

## Operational gotchas for implementing missions

- **iOS source pinning:** files under `apps/ios/` are provenance-bound by
  the simulator-proof `source_digest`; specs touching them must plan the
  recapture (`python3 tools/verify_ios_proof.py --advance-source-digest`
  is the digest remedy; provenance-bound sources need RECAPTURE — see
  memory `drift-gate-preflight`). Approval preflight blocks otherwise.
- **Theme tokens are generated.** Never hand-edit
  `apps/ios/AgentOS/Theme/Tokens.swift`; change the `DESIGN_SYSTEM.md`
  appendix and regenerate (`tests/test_ios_theme.py` diffs). S4's
  generated state table should follow the same pattern.
- **`AgentOS.xcodeproj` is generated by xcodegen** — never committed; CI
  runs the unsigned simulator compile gate; that compile is the canonical
  mechanical check for iOS-only slices.
- **Parity proof:** shared-semantic slices (S3, S4, S10, S11) carry
  `ui-surface-parity` obligations — affected consumers move together, and
  interaction changes need the control-inventory proof format. Simulator
  evidence is labeled simulator evidence, never device proof.
- **Lane expectations:** `apps/ios/**` and docs are outside the default
  `workflow.guarded_paths`, so pure-iOS slices ride the fast lane
  (approval preflight only). Server slices touching `agentos/web` routes
  or projections consumed by the web surface take the guarded lane. Plan
  review budget accordingly.
- **Envelope:** each slice above was scoped to ≤6 files / ≤1200 lines; if
  a spec draft exceeds it, split client adoption per surface rather than
  weakening the slice's deliverable class.

## Sequencing

S0/S0d immediately (cheap, unblocks). Then Phase 1 in order S1 → S2/S2w →
S3 → S4: these change what the app *is* and every later slice renders
their fields. Phase 2 S5 → S6/S7 (data before display), S8 after its
comps gate, S9 last in phase (juice on top of settled structure). Phase 3
in any order; S11 before any future Library visual work.

## Explicitly not in this plan

- APNs enablement, Live Activities, Dynamic Island (separate scaffold,
  README-documented, Brian-owned prerequisites).
- iPad Canvas arranging (published rollout sequence: web → iPhone → iPad
  Canvas; this plan only fixes the iPhone dead-end).
- Any change to mission/graph semantics — this is presentation and
  projection-contract work only; the six Build states themselves do not
  change.

## Findings → slices coverage

F1: S1+S2 · F2: S2 (+S12 hero fix) · F3: S3 · F4: S4 · F5: S5+S6 ·
F6: S7 (+S6 liveness) · F7: S10 · F8: S1+S2+S10 · F9: S0+S8 ·
F10: S8 · F11: S9 · F12: S12 · F13: S11 · F14: S0+S12 (+S0d decision).
