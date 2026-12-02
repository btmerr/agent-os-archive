---
title: iPad app — research synthesis and design doctrine
source: synthesis of the five 2026-07-21 research lanes (apple-ipados26-rulebook, best-ipad-apps-teardown, 3 grok briefs, kimi consult)
fetched: 2026-07-21
reverify: 180
topics: ipad, synthesis, doctrine, ux2, signature-interactions
status: geometry-only — pane names use the retired UX2 IA; map Inbox→Work, Fleet→Builds, Proofbook→the evidence surface per docs/design/DESIGN_SYSTEM.md; parked July 2026 snapshot, not refreshed while design work is outside Agent OS (owner ruling 2026-10-31)
---

# iPad Agent OS — research synthesis (the doctrine)

Five independent lanes (Apple primary corpus, best-apps teardown, X-discourse
×2, agents-on-iPad market, kimi consult) converged hard. This file is the
distilled doctrine that feeds the UX2 iPad tranche and design mode.

## 1. Product thesis — validated by the market lane

The 2026 field pattern IS this product's shape: **always-on host runs the
agents; iPad is the cockpit** ("nudge one, close cover" — viral Apr 2026). A
companion-app category exploded in months (Happy, Tactic Remote, Moshi, Mimi
Remote, Cursor Mobile, first-party remotes) — all **terminal glue with push**.
None has a mission model, evidence-led approvals, cross-provider review,
provenance, or verification. The shallow end is crowded (demand proven at
$3–20/mo); **the deep end — the control plane with a world-class cockpit — is
empty.** Viticci's razor names the gap: for AI tools "the web version is
always better than the iPad version — Claude included."

Field-written requirements (from complaints): approvals that never brick;
multi-agent multi-worktree board with live previews; keyboard-first + sketch/
annotate injection ("draw on my iPad then launch those sketches at claude
code" — verbatim wish, 18 Jul 2026); portable visual review (diffs +
screenshots + sim states); "seeing what the agent did" = verification made
visible. These map 1:1 onto evidence packs, Flight Deck, Pencil markup, and
the proof-matrix culture.

## 2. The five signature interactions (each traceable to a proven pattern)

1. **The Decision Desk** — Inbox beside Proofbook, persistently (13"), the
   selected item always highlighted (HIG split-view rule). One tap = dossier
   in place; zero navigation. [kimi geometry + HIG]
2. **The Stage Timeline** — RUN → VERIFY → REVIEW → DELIVER as a magnetic
   track per engine lane (LumaFusion's hybrid timeline), with Flighty's
   one-line-per-flight density and **cause chains on every blocked state**
   ("show the inbound plane").
3. **Perspective Flip** — tap an agent → the entire cockpit re-perspectives to
   that agent's view (X32-Mix "sends-on-faders"). The fleet board becomes
   "what is claude doing, touching, spending, waiting on."
4. **The Provenance Canvas** — semantic zoom from forest → one artifact
   (Working Copy's commit graph), pinch/scrub through time (Muse boards;
   Procreate Dreams' Perform for replaying a run as a scrubbable movie with
   live annotation).
5. **Ink-to-Instruction** — Pencil markup on a dossier/diff as a REVISE input:
   anchored to file+line/claim/node (never freeform-ink-guessing), drafted
   into a bounded instruction, **shown for edit/confirm**, saved into the
   decision's provenance. [kimi credibility bar + verbatim field demand +
   PencilKit/PaperKit path; WWDC26 203 stroke recognition = the upgrade path]

## 3. Geometry (kimi's numbers, reconciled to iPadOS 26 windows)

iPadOS 26 note: there is no "Stage Manager mode" to design for — design for
the **continuous resize spectrum** with the tiling checkpoints (halves/thirds/
quadrants) as test sizes. Kimi's panes become the full-window layout at
canonical sizes; auxiliary windows (dossier tear-out) come free via
one-window-per-work-item (WWDC25 208).

- **13" landscape (~1366pt):** icon rail 80pt (expandable 240) · Inbox rail
  320pt · Fleet 806pt. Select a decision → Proofbook column slides in 380pt
  (Fleet compresses) or tears into its own window. Missions/System =
  list-detail 360/rest.
- **11" landscape (~1194pt):** rail 80pt · Inbox 300pt · Fleet 454pt;
  Proofbook = large sheet or tear-out window (no credible third pane).
- **Compact widths (window tiles/phone):** four-tab convertible bar
  (`.sidebarAdaptable`), one object per screen — the iPhone app's IA is the
  compact rendering, which iPadOS 26 windows can reach on iPad too.
- **Modal discipline:** Proofbook is a column/sheet/window, never a full-screen
  takeover; logs + provenance open as secondary windows; consequence-first
  confirms for risky verbs.

## 4. Compliance bars (mechanical gates for comps and builds)

- **Apple rulebook:** the 24 checkable rules in apple-ipados26-rulebook.md
  (windowing non-destructive resize, toolbar grammar, popover/sheet law, menu
  bar disabled-not-hidden, focus vs FKA, pointer hit regions, drag-drop
  multi-fidelity).
- **True-iPad criteria:** the 12-point list in best-ipad-apps-teardown.md §d —
  flattened navigation, sidebars not stretched tab bars, density-as-respect,
  total keyboard coverage, both orientations, Pencil never a gate.
- **Trust bar:** Flighty's law — one wrong alert and the app gets deleted;
  the attention channel gets calibrated before it gets rich.
- **Anti-patterns with names:** thinkorswim (density buried in menus), Muse's
  stylus-angle gestures (invisible gestures fail), StaffPad's pressure-erase
  (destructive acts never on Pencil gestures), dashboard-as-wallpaper (kimi:
  lead with attention, not telemetry), false-confidence Approve (speed
  without comprehension is a safety bug).

## Required gate — anti-fabrication before candidate presentation

Any **generated** design artifact (image caption, HTML comp, critique board
notes, or synthetic UI copy) must pass the deterministic anti-fabrication
gate before it is presented as a design candidate:

```bash
python3 tools/design_fabrication_gate.py path/to/artifact.md
```

The gate (`agentos/design_fabrication_gate.py`, CLI
`tools/design_fabrication_gate.py`) scores text against vendored doctrine and
tags each finding **REAL** vs **MOCKUP-ARTIFACT**. REAL findings block
presentation: claim-lexicon overclaims and banned spellings, denylisted
non-Agent-OS taxonomy (e.g. MDM/Jamf) crossed with `NODE_TYPES`, SHA-256-shaped
digests not on an allow-list of real hashes, and missing or misplaced
**DIVERGENCE-ONLY** labeling. DIVERGENCE-ONLY artifacts are critique material
only — they must never be promoted to a spec-authority path
(`docs/design/…`, product contracts, or implementation instructions).

Open gaps the gate does **not** claim to cover (and must not fake): summed
status tallies that fail to reconcile, and physically-impossible activity
timelines. Those need semantic/temporal understanding beyond a stdlib
deterministic checker; keep them in human critique (see CRITIQUE.md).

## 5. Open questions → next artifacts

1. Fleet board composition at 13": lanes-first vs missions-first — needs the
   two comps side by side (design-mode workload).
2. How far the "alive floor" signature goes on iPad (ambient pulse vs Flighty
   calm) — comp A/B.
3. Live Activities / widget for glanceable fleet state on iPad Lock Screen —
   scope against the APNs budget (ios-swiftui-craft).
4. The dossier auxiliary-window contract (what state travels, what stays) —
   spec during the current iPad Canvas tranche.
5. gpt-image-2 divergence boards — unblocked via the key-free
   `codex exec --ephemeral` path (TOOLBOOK § gpt-image-2); the key-gated
   script path remains unavailable.
