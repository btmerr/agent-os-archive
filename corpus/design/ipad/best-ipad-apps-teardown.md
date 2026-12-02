---
title: The best iPad apps in existence — design teardown for agent supervision
source: web-research agent (ADA records, Apple Behind the Design, MacStories/Viticci, Panic postmortems; URLs inline)
fetched: 2026-07-21
reverify: 180
topics: ipad, design, canon, patterns, monitoring, panic, flighty, true-ipad-criteria
status: parked July 2026 snapshot, not refreshed while design work is outside Agent OS (owner ruling 2026-10-31)
---

# The best iPad apps — design teardown for an agent-supervision iPad app

## (a) The verified canon, ranked by reverence

**Tier 1 — the untouchables (award-verified + designer-revered)**

1. **Procreate / Procreate Dreams** — consensus greatest iPad app ever. Four-icon
   interface over a full-bleed canvas; features nested so the surface stays
   minimal; QuickShape took ~3 years/hundreds of iterations ("making something
   simple is really complex"); ADA 2022 Inclusivity; Dreams won ADA 2024
   Innovation. (developer.apple.com/news/?id=e409h6ja)
2. **Things 3** — the taste benchmark; two ADAs; "beauty and delight in a task
   manager" (MacStories); draggable Magic Plus, purposeful animation,
   Today/Upcoming/Anytime/Someday scaffold.
3. **LumaFusion** — iPad App of the Year 2021; proved pro NLE on tablet; hybrid
   track-based+magnetic timeline; "rethink every operation to eliminate
   complexity and deep menus."
4. **Shapr3D** — ADA 2020; rebuilt CAD around touch+Pencil physical analogies;
   switching hidden gestures → explicit arrow-handles raised task success "by
   two orders of magnitude." (developer.apple.com/news/?id=i6qdbzn9)
5. **Ferrite Recording Studio** — the pro-audio existence proof (Jason Snell
   edits every podcast in it); revered for exposing AND remapping practically
   every function as a keyboard shortcut; Pencil waveform surgery.
6. **djay Pro** — three ADAs (2011 iPad, 2016, 2024 spatial); turntable
   metaphor; accessibility for visually-impaired DJs.
7. **Flighty** — ADA 2023 Interaction; the modern reference for consumer OPS
   MONITORING: airport-board hierarchy, delay forecasting with causes,
   best-in-class Live Activities. (developer.apple.com/news/?id=970ncww4)
8. **GoodNotes** — iPad App of the Year 2022; mainstream handwriting flagship.
9. **Working Copy** — desktop-class-on-iPad exemplar for DEVELOPER tools: full
   Git client, zoomable commit graph, diff viewers (text/image/hex), merge
   tooling. (workingcopy.app)
10. **StaffPad** — ADA winner; handwrite notation → engraved score; famous
    pressure-erase misfire is the cautionary Pencil-gesture tale.

**Tier 2 — revered by practitioners:** Concepts (infinite canvas + user-placed
radial tool wheel; Disney/PlayStation/Apple use it) · Nomad Sculpt ("nothing
else comes close") · Fantastical (identical design language Mac/iPad/iPhone) ·
**Panic on iPad** — Prompt 3 alive (GPU text engine, most polished native SSH
client); Status Board & Code Editor dead (see (c)) · Muse (Ink & Switch spatial
canvas; best-documented postmortem on novel iPad interaction) · **Play** (ADA
2025 Innovation; **acquired by Apple June 2026** — Apple literally bought the
design).

**Second shelf (verified, one line):** Bear (ADA 2017) · Craft (Mac AotY 2021)
· Pixelmator Photo (ADA 2019) · Affinity suite · Swift Playgrounds (code-left/
live-right split) · Codea · Moises (iPad AotY 2024) · Detail (iPad AotY 2025) ·
**Tide Guide (ADA 2026 Visuals)** · **Moonlitt (ADA 2026 Interaction)**.

## (b) 18 transferable design patterns for an agent-supervision iPad app

1. **Chrome recedes; the work is the screen** (Procreate's 4-icon UI). Fleet
   map/mission graph full-bleed and dark; toolbars summoned, never resident.
2. **Gestures replace buttons for top verbs — with visible fallbacks**
   (Procreate QuickShape; Muse counter-lesson: stylus-angle gestures "failed
   catastrophically with new users"). Hold-to-approve, swipe-to-defer — every
   gesture needs an on-screen twin.
3. **Explicit handles beat implicit magic** (Shapr3D: two orders of magnitude).
   Approval targets, node connectors, scrubbers must LOOK grabbable.
4. **Adaptive contextual controls** (Shapr3D shows only operations valid for
   the selection). Select a mission node → only its legal actions appear.
5. **One line per flight** (Flighty ← 50 years of airport boards). Fleet list =
   one dense line per agent: state color, mission, next milestone, ETA. No
   cards-with-padding.
6. **Show the inbound plane** (Flighty predicts delays 6h early and EXPLAINS
   WHY: late aircraft, ATC, ground stop). Every blocked/waiting state carries
   its upstream cause chain — that IS evidence-led supervision.
7. **Design for the disconnect** (Flighty degrades to an offline-renderable
   countdown at takeoff). Show last-heartbeat age everywhere; stale must look
   stale.
8. **Trust = zero false alerts** (Flighty: "One wrong alert, and the app would
   be deleted" — 2-year beta with 100 pilots). Calibrate the push channel
   before enriching it.
9. **Hybrid timeline: tracks + magnetism** (LumaFusion's celebrated
   compromise). Agent lanes as tracks; events snap magnetically when
   reordering/comparing runs.
10. **Direct manipulation of the data itself** (Ferrite: Pencil-cut waveforms;
    thinkorswim: stretch the chart to set ranges). Pinch a fleet chart to
    change its time window; drag on a log to select a replay range.
11. **Keyboard-shortcut-everything, remappable** (Ferrite's reverence source).
    Full triage (j/k, a=approve, d=diff) without touching glass.
12. **Pencil = precision instrument, never a requirement** (Snell: keyboard
    mostly, Pencil for fine cuts). Pencil hovers scrub timelines, annotate
    diffs; nothing requires it.
13. **Radial tool wheel in thumb-reach** (Concepts' 8-slot user-positioned
    wheel). A configurable corner wheel with the supervisor's 8 verbs beats a
    toolbar an arm-span away on 13".
14. **Zoomable provenance graph** (Working Copy: zoom out for the commit
    forest, in for one commit). The append-only artifact graph wants exactly
    this semantic zoom + its everywhere-diff-viewer.
15. **Spatial boards with nested zoom** (Muse's cards-within-boards pinch
    navigation). Missions as boards containing evidence cards; pinch out for
    portfolio, in for one decision's full context.
16. **Perform mode: record interaction against a running timeline** (Procreate
    Dreams' Perform, ADA 2024 Innovation). Replay an agent run as a scrubbable
    movie; annotate WHILE it plays.
17. **Composable panel board + external display** (Status Board's drag-to-place
    resizable panels + HDTV out; CARROT Weather's three-column customization).
    Let the user compose density; AirPlay a read-only war-room view.
18. **Severity as calibrated ramps along a route** (ForeFlight turbulence:
    gray→yellow→orange→dark-orange along the PLANNED ROUTE; Tide Guide's
    sky-bound palette). Encode fleet risk along each mission's planned path,
    not scattered badges.

## (c) Monitoring/ops on iPad — what exists and what it teaches

- **Panic Status Board (2013–2017) is the ghost that defines the category.**
  Modular drag-to-place widget grid (6 instant + 3 pro JSON/CSV/DIY panels),
  TV-out; "the most beautiful and thoughtfully designed iOS app ever made for
  displaying data on a big screen." Died for market reasons, not design: the
  audience was "almost entirely pro," pros demanded deep integrations a $10
  app couldn't fund; companies bought $3,000 TVs but wouldn't pay for
  software. Panic repeated the lesson with Transmit iOS and Code Editor
  ("wasn't selling enough to fund development"). For an in-house/own-stack
  tool the economics don't apply — build the thing Panic couldn't afford to.
  (blog.panic.com/the-future-of-status-board/)
- **ForeFlight proves life-critical ops monitoring works on iPad** (the EFB
  replaced paper in real cockpits): glanceable severity ramps, hazard PROFILE
  VIEW along the planned route, crowdsourced sensors (50x more turbulence
  reports than manual PIREPs).
- **Live-audio consoles made the iPad a CONTROL SURFACE:** X32-Mix (10
  simultaneous iPads; engineers "walk the room"); Mackie eliminated the FOH
  desk. Killer transferable interaction: **sends-on-faders** — one tap
  re-purposes the whole board to a single monitor mix's perspective → flip the
  entire cockpit into one agent's view.
- **Wall-mounted dashboards are Status Board's living descendants:** HomePad,
  DimDash (proximity wake via front camera — display sleeps until approached),
  Viz Designer (design on Mac, display on iPad).
- **Trading (thinkorswim):** great direct-manipulation charts, but the
  CAUTIONARY example — "features buried in extra levels of menus." Density
  without navigation flattening fails.
- **Renaissance signal:** monitoring/tracker apps now win ADAs — Flighty 2023,
  Tide Guide + Moonlitt 2026, The Outsiders + Harvee 2026 finalists.
- **Platform caution:** iPadOS still kills background work (Final Cut exports
  cancel on app-switch — Viticci: "absurd"). Design to REATTACH to server
  truth instantly, never pretend to be always-on.

## (d) True iPad app vs scaled-up iPhone app — criteria

From Apple's "Designed for iPad" (WWDC20 10206) + Viticci 2024-25:

A TRUE iPad app: (1) flattens navigation — updates parts of the screen, not
full-screen transitions; (2) sidebars (even doubled), never a stretched iPhone
tab bar; (3) replaces modals with inline edits, popovers, side panels; (4)
maximizes density (Files shows 3x more than iPhone) — density is respect for a
pro; (5) keyboard first-class: full shortcut map, ⌘K palette, remappable; (6)
pointer + modifier keys on custom controls; (7) proper multiwindow; (8)
responsive during animation — input never blocked by transitions; (9) layout
parity in BOTH orientations (LumaFusion ships full-feature portrait AND
landscape); (10) Pencil for precision, never as a gate; (11) drag-and-drop
between panes and apps; (12) earns "the device becomes the content" moments.

A SCALED-UP iPHONE app: bottom tab bars in a 13" window; full-screen modals
for every action; one-item-at-a-time navigation stacks; no shortcuts/palette;
phone-density lists floating in whitespace; features gated to "see our web
app."

Viticci's razors: "If the same limitations are shared between a phone and
tablet, what's an iPad app but an iPhone version dressed up with a larger
layout?" And the 2025 observation: for AI tools "the web version is always
better than the iPad version" — Claude included. Named negatives: Todoist,
Readwise Reader, Google Workspace. Positives: Working Copy, Ferrite,
Procreate, Fantastical, iA Writer, Things, Ivory, GoodNotes.

## The one-sentence synthesis

Build Flighty's evidence-led one-line board on top of Working Copy's zoomable
provenance graph, with LumaFusion's hybrid timeline for fleet history,
Shapr3D's explicit-handle + context-tool grammar for approvals, Ferrite's
total-keyboard coverage, X32-Mix's perspective-flip, and Procreate's
discipline that the graph — not the chrome — owns the screen; Panic's Status
Board proves the aesthetic bar, and its business failure mode doesn't apply
when you own the whole stack.
