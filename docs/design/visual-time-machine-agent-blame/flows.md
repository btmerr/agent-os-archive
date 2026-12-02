# Product flows

## Flow 1 — Recover a known-good visual

**Outcome:** A creator recovers a trusted source state as a new runnable Build
without losing the current direction.

```mermaid
flowchart TD
  A["Canvas · current Version 15"] --> B["Open visual history"]
  B --> C["Select Version 12 · Known Good"]
  C --> D["Compare with current"]
  D --> E{"Which direction should continue?"}
  E -->|Version 12| F["Restore this version"]
  E -->|Current| G["Keep current"]
  E -->|Blend| H["Fix forward from this version"]
  F --> I["Confirm target, scope, preservation, replay claim"]
  I --> J["Restore as new build"]
  J --> K["Request accepted · Build is Building"]
  K --> L{"Reproduction result"}
  L -->|Matched| M["Version 16 · Current · Restored from 12"]
  L -->|Source restored, replay failed| N["Preserve source + visual · offer bounded recovery"]
  M --> O["Resume Work with Version 12 bound as reference"]
  N --> O
```

### Key screens

1. Canvas with bottom visual timeline.
2. Full-screen side-by-side Compare.
3. Focused restore consequence dialog/sheet.
4. Pending Build with preserved source identity.
5. Restored result or honest replay-failure state.

### Proof obligations

- The comparison is bound to exact Versions and matched capture context.
- The new Build exists before **Restoration requested** is shown.
- **Restored** appears only after the declared source/reproduction boundary.
- Version 15 remains inspectable and forkable.
- Back/close returns to the selected timeline position.

## Flow 2 — Ask why a visual changed

**Outcome:** A creator understands the strongest supported causal chain and can
act without reading raw agent transcripts.

```mermaid
flowchart TD
  A["Select mobile navigation in Canvas"] --> B["Why did this change?"]
  B --> C["Resolve runtime target + capture identity"]
  C --> D{"Attribution basis"}
  D -->|Exact| E["Exact mapping + first affected Version"]
  D -->|Associated| F["Screen/component association + limitation"]
  D -->|Possible| G["Several plausible causal changes"]
  D -->|Unknown| H["No specific attribution · keep Build-level evidence"]
  E --> I["Concise causal steps"]
  F --> I
  G --> I
  H --> I
  I --> J["Compare before and after"]
  J --> K{"Next useful action"}
  K --> L["Protect this quality"]
  K --> M["Fix forward"]
  K --> N["Restore or fork"]
```

### Key screens

1. Canvas selection with persistent target outline.
2. Agent Blame right inspector or compact bottom sheet.
3. Before/after Compare pinned to first affected Version.
4. Technical details disclosure with evidence links.

### Proof obligations

- The selected target has a stable accessible name.
- Confidence and evidence basis are visible before the summary.
- The explanation distinguishes owner intent, implementing Build, correction,
  review, and delivery.
- Model narration never becomes causal evidence.
- Unknown remains a useful state rather than an error.

## Flow 3 — Protected visual drift in Autopilot

**Outcome:** Agent OS pauses only for material judgment, preserves both
directions, and resumes from an explicit owner decision.

```mermaid
flowchart TD
  A["Known Good Version + protected mobile navigation"] --> B["Autonomous Build produces Version 21"]
  B --> C["Capture with same route, viewport, fixture, method"]
  C --> D{"Material divergence with sufficient evidence?"}
  D -->|No| E["Record comparison in Build timeline · keep working"]
  D -->|Uncertain| F["Preserve evidence · do not interrupt or auto-revert"]
  D -->|Yes, owner judgment needed| G["Build becomes Needs you"]
  G --> H["Coalesced drift notification"]
  H --> I["Compare with Known Good"]
  I --> J{"Owner decision"}
  J -->|Intentional change| K["Keep building · record decision"]
  J -->|Regression| L["Restore / fix forward from Known Good"]
  J -->|Mixed| M["Protect selected quality + bounded correction"]
  K --> N["Resume Build"]
  L --> N
  M --> N
```

### Interruption semantics

- Title: **This build changed a protected visual**
- Body: **The mobile navigation no longer matches your Known Good version.
  Both versions are preserved.**
- Primary: **Compare with Known Good**
- Alternative: **Keep building**
- Tap target: exact Canvas comparison, not home or a generic inbox.

### Stale and duplicate cases

- A newer Version updates the existing episode; it does not create a new stack
  of alerts.
- A decision taken on another device withdraws the action and opens its receipt.
- Offline **Keep building** waits for exact rebinding; it does not optimistically
  resume the Build.
- If the protection is retired, the interruption closes and the card leaves
  **Needs you**.

## Flow 4 — Compare multi-model directions

**Outcome:** Parallel engines produce visibly distinct, evidence-comparable
directions; the creator selects a product result rather than a favorite model.

```mermaid
flowchart LR
  A["Work intent + shared constraints"] --> B["Candidate Build A"]
  A --> C["Candidate Build B"]
  A --> D["Candidate Build C"]
  B --> E["Normalized captures"]
  C --> E
  D --> E
  E --> F["Canvas direction gallery"]
  F --> G["Compare two directions"]
  G --> H{"Decision"}
  H -->|Select| I["Continue selected direction as new Build"]
  H -->|Combine| J["New bounded Work referencing both directions"]
  H -->|Keep exploring| K["Preserve independent branches"]
  I --> L["Selection receipt + exact lineage"]
  J --> L
  K --> L
```

### Rules

- All candidates share route, viewport, fixture, and capture policy where
  comparison claims equivalence.
- Direction names describe the product idea: **Quiet document**, **Focused
  studio**, **Spatial canvas**. Model identity is secondary metadata.
- Agent critiques are labeled judgments. Observed checks and limitations are
  separate.
- **Select direction** creates exact lineage; combining always creates a new
  Build rather than silently merging patches.

## Flow 5 — Missing or unreplayable Version

**Outcome:** The feature remains useful and truthful when only part of a
checkpoint survives.

```mermaid
flowchart TD
  A["Select Version 8"] --> B{"Available artifacts"}
  B -->|Visual + source + runtime| C["Normal compare/restore"]
  B -->|Visual + source only| D["Code-restorable · runtime inputs missing"]
  B -->|Visual only| E["Visual reference · no restore action"]
  B -->|Metadata only| F["Lineage retained · preview missing"]
  D --> G["Restore source as new Build"]
  G --> H{"New runtime succeeds?"}
  H -->|Yes| I["Record new reproduction evidence"]
  H -->|No| J["Keep code-restored result + diagnostics + retry path"]
  E --> K["Fix forward using visual reference"]
  F --> L["Inspect Work/Build evidence"]
```

### Required copy

- **Runtime unavailable** — “The visual and exact source state are saved, but
  this Version cannot currently be relaunched with its original runtime.”
- **Visual reference only** — “You can compare or use this image as a reference.
  Agent OS cannot restore its source state.”
- **Preview missing** — “The Version history remains, but its visual artifact is
  no longer available.”

The Version is never silently hidden because one artifact or replay step failed.
