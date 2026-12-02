# Component specification

## Reuse before addition

The feature reuses the current Work / Canvas / Builds component families:

- Navigation item
- Work view switch
- Canvas annotation
- Work handoff
- Build state badge
- Build row
- Review decision
- Notification card
- Settings toggle and control row

Existing components keep their current node authority and semantics. New
families cover only information or interaction that cannot be expressed by the
current set.

## Shared component rules

- Components use the existing WC variables and text styles.
- Variants express meaningful state, not every possible content combination.
- Current, selected, Known Good, confidence, and failure are readable without
  color.
- Model/provider is secondary metadata except in an explicit candidate
  comparison or attribution detail.
- Labels describe effects. Generic **Accept**, **Continue**, **Done**, and
  **Manage** are not legal actions.
- Restoration actions never imply an in-place reset.
- Component descriptions state source object, bound identity, and degraded
  behavior so implementation cannot make stronger claims than the data.

## 1. History / Version card

**Figma name:** `WC / History / Version card`

**Purpose:** Make one visual Version recognizable, selectable, and safe to act
on without exposing commit metadata.

**Anatomy:**

1. visual preview with declared route/device crop;
2. ordinal or user label, for example **Version 12**;
3. one status label: **Current**, **Known Good**, **Restored**, or none;
4. relative time;
5. one-line visible change summary;
6. optional degraded-preview message.

**Variant properties:**

- `Status = Intermediate | Current | Known Good | Restored`
- `Selection = Default | Selected`
- `Artifact = Available | Missing`

This produces 16 possible combinations, below the 30-variant ceiling. Impossible
combinations such as `Missing + visual thumbnail` are prevented in component
examples and implementation tests.

**Behavior:**

- Click/tap selects without navigating.
- Enter/Space selects; a second activation opens Version details.
- Selection updates the preview and action region but preserves timeline scroll.
- Current and Known Good may refer to the same Version; in that case render one
  combined line, **Current · Known Good**, rather than two badges.
- A missing preview remains selectable if source identity or lineage survives.

**Responsive:**

- Desktop: 184–224 px thumbnail width in horizontal filmstrip.
- Compact/iPhone: 152–176 pt cards with scroll snapping and partial next-card
  affordance.
- iPad: 196–224 pt cards; keyboard focus and Pencil hover may preview but never
  commit selection.

## 2. History / Timeline marker

**Figma name:** `WC / History / Timeline marker`

**Purpose:** Express chronology and meaningful boundaries when the thumbnail
strip is compressed or virtualized.

**Variant properties:**

- `Status = Intermediate | Current | Known Good | Restored`
- `Selection = Default | Selected`

**Anatomy:** semantic dot, optional connector, ordinal label. The connector is
decorative and omitted from the accessibility tree.

**Rule:** Do not show a marker for every file write or agent turn. One marker is
one meaningful captured Version.

## 3. History / Replay strength

**Figma name:** `WC / History / Replay strength`

**Purpose:** State the strongest supported claim when that claim changes an
action or expectation.

**Variants:**

- `Strength = Visual reference | Code-restorable | Runtime-replayable | Visually reproduced`
- `State = Available | Degraded`

**Placement:** Version details, restore confirmation, and replay failure only.
It is deliberately absent from the default card to reduce badge noise.

**Copy examples:**

- **Code-restorable** — “Agent OS can create a new Build from this exact source
  state. Relaunch still depends on the listed runtime inputs.”
- **Visually reproduced** — “Agent OS relaunched the saved views and observed a
  match using the recorded comparison method.”
- **Runtime unavailable** — “The visual and source state remain saved, but the
  previous runtime cannot currently be relaunched.”

## 4. Compare / Mode control

**Figma name:** `WC / Compare / Mode control`

**Purpose:** Switch interpretation without changing either selected Version.

**Variants:** `Mode = Side by side | Overlay | Changes`

**Rules:**

- Side by side is default and must work without image processing.
- Overlay is available only for aligned captures.
- Changes appears only when a declared comparison exists.
- The control preserves zoom, pan, target route, viewport, and selected
  difference where the mode supports them.
- A mode disabled by mismatched captures states the reason in context; it is not
  a silent disabled icon.

## 5. Compare / Identity bar

**Figma name:** `WC / Compare / Identity bar`

**Purpose:** Prevent false comparison by keeping exact operands and capture
context visible.

**Anatomy:**

- left Version label and status;
- comparison relation;
- right Version label and status;
- route/scene;
- viewport/device and appearance;
- stale or mismatch warning when applicable.

**Behavior:** Each operand can be replaced deliberately. Current movement does
not silently replace a pinned right-hand Version; instead offer **Compare with
latest**.

## 6. Blame / Attribution summary

**Figma name:** `WC / Blame / Attribution summary`

**Purpose:** Answer what was selected, when it first changed, and how strong the
causal mapping is.

**Variants:**

- `Basis = Exact | Associated | Possible causes | Unknown`
- `Target = Element | Screen | Behavior | Version`

**Anatomy:** selected target name, first affected Version, basis label, one
sentence basis, and primary action **Compare before and after**.

**Copy:**

- **Exact** — “This navigation component has a stable runtime and source
  identity. The linked change first appears in Version 14.”
- **Associated** — “This screen belongs to files changed only by Build 142, but
  Agent OS cannot attribute individual pixels.”
- **Possible causes** — “Three related changes may contribute. Review them
  together before recovering this area.”
- **Unknown** — “Agent OS cannot link this selection to a specific change yet.”

Never collapse these into a numeric confidence percentage.

## 7. Blame / Causal step

**Figma name:** `WC / Blame / Causal step`

**Purpose:** Show the human-and-agent sequence without turning the interface
into a transcript.

**Variants:**

- `Kind = Intent | Plan | Build | Correction | Review | Delivery`
- `State = Default | Selected`

**Anatomy:** ordered position, kind, concise event, actor/model when relevant,
time, and evidence link. The vertical connector is decorative.

**Representative sequence:**

1. **Intent** — Brian asked to simplify mobile navigation.
2. **Build** — Claude implemented the first responsive direction.
3. **Correction** — Codex restored accessibility behavior after review.
4. **Review** — Independent review confirmed keyboard and touch paths.
5. **Delivery** — Version 14 became current.

Raw prompts and diffs live behind **Technical details**.

## 8. Constraint / Protected quality

**Figma name:** `WC / Constraint / Protected quality`

**Purpose:** Make a selected quality an explicit, editable future Work
constraint.

**Variants:**

- `State = Active | Drifted | Unavailable`
- `Scope = Element | Screen | Flow | Visual language`

**Anatomy:** plain-language quality, scope, source Known Good Version, latest
comparison result, and edit/retire actions.

**Copy example:**

> Preserve the compact navigation structure and keep all four destinations
> available at 390 px.

Do not store only “keep this” or an image region. The constraint needs
interpretable text plus evidence references.

## 9. Recovery / Consequence panel

**Figma name:** `WC / Recovery / Consequence panel`

**Purpose:** Explain the selected recovery path before commitment.

**Variants:** `Action = Restore | Fork | Fix forward`

**Restore anatomy and copy:**

- **Restore Version 12 as a new Build?**
- “Your current Version and later history stay available. Agent OS creates a
  new Build from this exact source state, then reproduces the saved views before
  it becomes current.”
- source Version, scope, replay strength, known limitations;
- primary **Restore as new build**;
- secondary **Fork a direction**;
- tertiary **Cancel**.

**State distinction:** default, request accepted, pending reproduction,
completed, failed, permission blocked, and stale target are separate content
states rather than visual variants of the action button alone.

## 10. Candidate / Direction card

**Figma name:** `WC / Candidate / Direction card`

**Purpose:** Compare materially different multi-model results under equivalent
capture conditions.

**Reuse decision:** This is a composition built from the Version card,
comparison identity, Build state, and review decision. It is not a new base
component until implementation proves a repeated anatomy that the Version card
cannot express.

**Anatomy:** large result preview, direction name, one-sentence intent, observed
evidence, limitations, secondary model metadata, and **Compare direction**.

**Rule:** Model names never replace meaningful direction names. “Claude,”
“Codex,” and “Grok” are not product concepts.

## 11. Drift / Decision card

**Figma name:** `WC / Drift / Decision card`

**Purpose:** Present the exact protected-quality decision in the durable
**Needs you** surface.

**Reuse decision:** Extend the current Notification card and Review decision
families; do not create a separate notification grammar.

**Copy:**

> **This build changed a protected visual**
>
> The mobile navigation no longer matches your Known Good version. Both
> versions are preserved.
>
> **Compare with Known Good** · **Keep building**

**States:** active, acknowledged, stale, decided elsewhere, permission changed,
offline, resumed, and superseded. The durable Build state remains the source of
truth.

## Component matrix

| Family | Desktop web | Compact web/PWA | iPhone | iPad | Push |
| --- | --- | --- | --- | --- | --- |
| Version card | Full thumbnail filmstrip | Snap carousel | Snap carousel | Filmstrip + keyboard/Pencil | — |
| Timeline marker | Full | Compact | Compact | Full | — |
| Replay strength | Details/confirm | Details sheet | Details sheet | Inspector | — |
| Compare mode | Top control | Bottom sheet control | Bottom sheet control | Top control | — |
| Compare identity | Full | Compact summary | Compact summary | Full | — |
| Attribution summary | Right inspector | Bottom sheet | Bottom sheet | Right inspector | — |
| Causal step | Inspector | Sheet list | Sheet list | Inspector | — |
| Protected quality | Work/inspector | Work/details | Work/details | Work/inspector | Summary only |
| Recovery consequence | Dialog/sheet | Full-height sheet | Native sheet | Popover/sheet | Deep-link only |
| Drift decision | Needs you card | Needs you card | Needs you card | Needs you card | Compact semantic payload |
