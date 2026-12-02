---
title: iPad supervision app — kimi design consult (pane geometry, Pencil, steals)
source: kimi CLI headless consult
fetched: 2026-07-21
reverify: 180
topics: ipad, layout, pencil
status: transcript-of-record — vocabulary predates the Work/Builds/Library model; parked July 2026 snapshot, not refreshed while design work is outside Agent OS (owner ruling 2026-10-31)
---

• # iPad-native supervision app — design consult

  ## 1. Five iPad-specific opportunities for supervision work

  1. **A true three-pane supervisor cockpit.** The 13" iPad’s 4:3 landscape aspect ratio and ~1366 pt width let you keep **Inbox**, **Fleet**, and **Proofbook** visible at once without the vertical compromise of a 16:9 laptop. This is not multi-window window-management theater; it is a single, coherent control surface where attention, live state, and decision detail coexist.

  2. **Interruptible deep-dive via Stage Manager.** Supervision is constant context switching. On iPad you can tear a decision’s Proofbook into its own compact window and leave the Fleet board live behind it. The tablet’s app-centric windowing means returning to the fleet is one gesture, not a `Cmd+Tab` lottery, and your scroll position, filters, and selected mission survive.

  3. **Touch-first triage at interruption speed.** Swipe an Inbox item to Approve/Defer/Revise, two-finger scrub to dismiss a batch, pinch a mission card to expand its stage rail, long-press an engine to inspect its load. High-volume human disposition needs gestures, not menu bars.

  4. **Apple Pencil as a review instrument, not an input method.** Circling a diff hunk, bracketing a proof claim, or underlining a consequence line is how senior reviewers actually think. The iPad is the only platform where that natural act can become a structured, bounded agent instruction.

  5. **A dedicated peripheral-awareness display.** iPad can sit beside a laptop as a persistent Fleet board / attention radar, always on, glanceable, and separate from the machine the agent is actually modifying. Laptops can’t be both work device and heads-up display without window fatigue.

  ---

  ## 2. Five failure modes to avoid

  1. **Dashboard-as-wallpaper.** The Fleet board shows every engine and mission but buries what needs the human. Activity becomes decoration; the user learns to ignore it. Lead with attention, not telemetry.

  2. **Density without touch translation.** Porting a web console’s tables, log panes, and hover menus to iPad produces tiny targets and illegible monospace. Supervision interfaces are not dashboards; they are touch-first control surfaces.

  3. **Decision isolation.** Opening Proofbook full-screen hides the mission stage, engine health, and provenance graph. Approving in a vacuum is dangerous. The dossier must always sit next to its context.

  4. **State vaporization on context switch.** Rotation, Split View, backgrounding, or promoting a window via Stage Manager will reset scroll position, selected mission, and active filters unless you persist them aggressively. Supervision depends on durable context.

  5. **False-confidence affordances.** A big **Approve** button without a plain-language consequence trains users to tap through. Speed without comprehension is a safety bug in autonomous-agent supervision.

  ---

  ## 3. Layout architecture

  ### Global navigation
  - Persistent **vertical sidebar / space switcher**: 80 pt icon-only rail by default, expandable to 240 pt on 13".
  - The Inbox icon always carries an **amber badge** when items need the human; the Fleet icon carries a live health dot.
  - Four spaces in fixed order: **Inbox**, **Fleet**, **Missions**, **System**.

  ### 13" iPad Pro landscape (1366 × 1024 pt)
  - Default **supervisor cockpit**:
    - Sidebar expanded: 240 pt.
    - Inbox rail: 320 pt.
    - Fleet board: 806 pt.
  - Selecting a decision:
    - Fleet compresses to ~460 pt.
    - **Proofbook detail column** slides in from the right: 380 pt.
    - User can collapse the Inbox rail to give Proofbook ~560 pt, or tear the Proofbook into a secondary Stage Manager window.
  - **Missions / System** replace Inbox+Fleet with a standard list-detail split:
    - List: 360 pt.
    - Detail: remaining space.

  ### 11" iPad Pro landscape (1194 × 834 pt)
  - Sidebar collapsed to 80 pt rail.
  - Main area split:
    - Inbox: 300 pt.
    - Fleet: 454 pt.
  - Selecting a decision opens **Proofbook as a large sheet** over the Fleet side. There is not enough width for a credible third pane.
  - For side-by-side review, the user promotes the sheet to a secondary Stage Manager window.
  - **Missions / System** take the full main area as list-detail.

  ### Portrait
  - Sidebar collapses to a bottom tab bar.
  - All spaces are full-screen:
    - Inbox: list → detail sheet.
    - Fleet: full canvas.
    - Missions: list → pushed detail.
    - System: settings-style split.

  ### Modal discipline
  - Proofbook is a **detail column or sheet**, never a default full-screen takeover.
  - Engine logs and provenance graph open as **secondary windows**.
  - Approve / Revise confirmations use a **consequence-first sheet**: state what will happen, what changes, and how it is bounded before the button is active.

  ---

  ## 4. Apple Pencil markup-as-revise-input

  It is **not a gimmick** — but only if the ink is grounded in structured evidence.

  The credible version:
  - **Anchored markup.** A circle or underline on a diff hunk maps to file path + line range; on a proof paragraph it maps to claim ID; on the provenance graph it maps to node IDs.
  - **Ink-to-intent extraction.** PencilKit handwriting recognition plus region mapping drafts a bounded revision instruction, e.g. *"widen the path check to include hidden files"* for a circled regex.
  - **Explicit staging.** The inferred instruction is shown to the user for edit and confirmation. It is never sent as raw ink.
  - **Persistent provenance layer.** Markup is saved as part of the decision record, not as decoration.
  - **Keyboard parity.** Pencil is an alternative, not a replacement. It excels at *"this boundary looks wrong"* or *"explain this cluster"*; it loses to the keyboard for precise code syntax.
  - **Use hover and lasso.** Apple Pencil hover previews the anchored context; lasso selects a region and converts it into a structured comment or revision.

  If the implementation just lets users draw freeform circles that an LLM later guesses at, it is a gimmick. If it turns spatial critique into bounded, editable instructions, it becomes a first-class supervision input.

  ---

  ## 5. Three reference apps to study

  1. **Things 3** — *steal the inbox-processing ritual.*
     - Apply one-item-at-a-time focus to the Inbox.
     - Use clear disposition actions (Approve / Revise / Defer) with satisfying completion states.
     - Copy the badge-driven navigation so the amber "needs you" signal is unavoidable.

  2. **Obsidian** — *steal graph + multi-pane research.*
     - Use the local graph view as the provenance graph: zoom, pan, and click through related decisions and missions.
     - Copy split panes and secondary-window support so users can cross-reference a mission, its proof, and its engine logs without losing place.
     - Adopt backlinks / related references to surface missions that share evidence.

  3. **LumaFusion** — *steal the stage timeline and dual-view layout.*
     - Model RUN → VERIFY → REVIEW → DELIVER as a horizontal magnetic stage track with a visible playhead.
     - Use the timeline for fleet-wide stage awareness and the viewer area for the proof detail of the selected stage.
     - Copy the precision-editor pattern for drilling into a stage’s logs or artifacts without leaving the rail.

