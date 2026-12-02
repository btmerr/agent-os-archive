# Claude handoff: align the Agent OS TUI with Work / Builds / Library

Status: **retired; delivered in PR #258**

This one-time integration handoff is historical evidence. Current product
meaning comes from `docs/design/DESIGN_SYSTEM.md` and this package's
`README.md`; current operator behavior comes from `agentos/tui.py`,
`agentos/tui_app.py`, `docs/AGENT_API.md`, and `docs/OPERATIONS.md`. Do not use
the branch, checkpoint, or task instructions below to start new work.

Design authority version: `1.2.2`

Integration branch: `codex/work-web-completion`
Authority checkpoint: `caffbd0`

## Why this reset exists

The TUI was built against the retired cockpit direction. The current product
direction is **Work / Canvas / Builds**, with **Library** as the third global
destination. The TUI remains valuable, but it must stop teaching a competing
product model.

This is not a request to imitate the web interface in a terminal. The TUI is an
operator console. Monospace, dense tables, keyboard operation, raw identifiers,
and diagnostic depth are appropriate there. Consistency means that the TUI
shares the product's state meaning, attention rules, action consequences, proof
hierarchy, and vocabulary at its primary level.

## Read these sources in order

1. `docs/design/DESIGN_SYSTEM.md`
2. `docs/design/work-canvas-builds/reference-manifest.json`
3. `docs/design/work-canvas-builds/tokens.json`
4. `.claude/skills/ui-surface-parity/SKILL.md`
5. Figma `FIGMA_FILE_KEY_1`
   - Builds page `94:2`
   - Desktop all states `94:6`
   - Compact all states `94:73`
   - Build state component `86:20`
   - Build row `86:63`
   - Review decision `86:70`
6. Current runtime and tests:
   - `agentos/tui.py`
   - `agentos/tui_app.py`
   - `tests/test_tui.py`

Do not use the old Inbox / Fleet / Missions / System proposal, Mission Atelier
reset studies, Design System 2.0 cockpit styling, or historical Atlas specimens
as current direction.

## Product and operator boundary

The consumer product model is:

- **Work** — explore, write, attach context, and decide what matters.
- **Note / Canvas** — two views of one Work item.
- **Builds** — delegated execution created from approved Work.
- **Library** — durable Knowledge and accepted Visuals.
- **Handle it** — the Work-to-Build handoff.

The backend still uses Mission, Run, Decision, Evidence, Review, PullRequest,
Receipt, Idea, and Conversation records. Those remain authoritative.

The TUI may expose backend nouns and raw lifecycle states inside explicitly
operator-oriented detail. They must not remain the primary information
architecture or the first labels a person reads.

Do not add fake Work or Library tabs before those APIs exist. Omission is more
truthful than an empty or disabled destination that implies support.

Internal endpoint names, payload fields, classes such as `MissionScreen`, and
pure helpers such as `mission_row` do not need cosmetic renaming. The product
reset governs visible hierarchy and meaning, not backend identifiers.

## Target TUI information architecture

Replace the current top-level `Work / History / Brain / Backlog` model with:

1. **Builds**
   - Active Builds first.
   - Human-readable Build state, goal, repository, engine, and age.
   - Routine progress stays quiet.
   - Selecting a row opens Build detail.
2. **Needs you**
   - Only real open decisions, clarification, approval, or recovery choices.
   - Each row states why attention is needed and which Build is affected.
3. **History**
   - Finished, Couldn’t finish, and Stopped Builds.
   - Preserve source Work and proof links when available.
4. **Operator**
   - Raw Missions, Brain, Backlog, burn, health, IDs, lifecycle states, and
     diagnostic streams.
   - This is the disclosed expert layer, not the product front door.

Keyboard shortcuts may remain numeric, but their labels and order must match the
new tabs. Preserve fast refresh, history pagination, and direct decision access.

## Build state contract

The primary TUI must use exactly these six labels:

| Product state | Meaning | Terminal treatment |
| --- | --- | --- |
| Building | Planning or execution is progressing | indigo/blue approximation + `●` |
| Needs you | A real human decision or recovery choice is open | amber + `■` |
| Ready to review | A real result and proof are available | indigo/blue approximation + `◆` |
| Finished | A durable merge, settlement, or accepted-result receipt exists | sage/green + `✓` |
| Couldn’t finish | Execution ended unsuccessfully with no current continuation decision | red + `✕` |
| Stopped | A durable person-initiated cancellation exists | dim/neutral + `■` |

Words and glyphs carry state; color is never the only signal.

Unknown, incomplete, stale, or schema-invalid input must render neutral and
must never fall through to Finished or Ready to review.

Do not derive this mapping independently in `tui.py`. Consume the shared
server/Python Build projection being introduced on
`codex/work-web-completion`. If that projection is not present on your base,
do not create a second mapping table. You may complete the attention, action,
confirmation, proof, and semantic-color corrections against raw operator
states first, then adopt the shared Build labels when the projection lands.

Raw lifecycle states may still appear in the Operator tab and disclosed detail,
clearly labeled as internal state.

## Color and attention reset

The current TUI makes active work green. That conflicts with the new semantic
system.

- Indigo is commitment, selection, focus, Building, and Ready to review.
- Sage/green is accepted or Finished truth.
- Amber is reserved for real Needs you attention.
- Red is failure or destructive consequence.
- Stopped, resting, historical internals, and unknown state are neutral/dim.

Do not show an attention count unless it is derived from real open decisions.
Do not use amber for ordinary waiting, selected rows, warnings without a human
action, or decorative emphasis.

In particular, raw `SPEC_READY`, `WAITING`, and `blocked_reason` do not prove
that a human is needed. The current status count sourced from open Decisions is
the correct attention source. Keep health, failures, and `0 needs you` as
separate truths; a green `clear` label must not imply the whole system is
healthy.

## Build detail composition

The current `MissionScreen` leads with raw state, mission ID, and a stream.
Replace the primary reading order with:

1. Build state and human-readable outcome/current activity.
2. Goal, repository, source Work when available, and last meaningful change.
3. The current human action, if one exists.
4. Chronology of planning, execution, verification, review, and delivery.
5. Proof: exact revision/digest, verification result, independent review, and
   delivery/merge/settlement receipt.
6. Recovery: what failed, what was retained, what may already have changed,
   and the safest next action.
7. Disclosed operator details: Build/Mission ID, engine, raw lifecycle state,
   event stream, paths, and diagnostics.

The stream remains useful, but it is diagnostic depth rather than the product's
main explanation.

## Actions and feedback

Primary action labels must describe their exact effect:

- `Answer`
- `Approve exact plan` when the digest and base commit are present
- `Stop this Build`
- `Retry`
- `Open draft PR`
- `Ask for changes`
- `Open operator details`

Do not add a generic `Accept result`.

`Ask for changes` must use the supported digest-bound successor/revision flow.
Do not simulate it with a local state change.

The existing flash pattern `<action> · accepted` is insufficient for
consequential work. Distinguish:

1. request accepted;
2. Build pending or waiting;
3. durable outcome observed;
4. receipt available.

Confirm only actions whose externality, authority boundary, irreversibility, or
duplicate risk warrants confirmation. The confirmation must name the target and
effect. A failed action must say what was preserved and whether retry is safe.

The current `eligible_actions` helper is not authoritative enough: it infers
approve, retry, and review-decision actions from raw state. Replace that logic
with server-advertised actions/capabilities or the shared authoritative
projection. Digest and base-commit presence remain required for approval, but
they are not sufficient by themselves. A failed Build is not necessarily
retryable, and a waiting Mission does not necessarily have an open Decision.

## Decisions

The Decision screen is directionally strong and should retain:

- why now;
- numbered options;
- per-option effects;
- ignored consequence;
- explicit confirmation.

Change the surrounding language from Mission-first to Build-first. The affected
Build goal should be primary; raw Mission identity belongs in operator detail.
After an answer, reload canonical state and show acknowledgement separately from
the actual resumed outcome.

## Truth and continuity requirements

- Never invent progress, percentage, success, proof, review, attention, cost,
  or available actions.
- Keep the selected Build stable during background refresh.
- Preserve table cursor, active tab, scroll position, and detail context after
  refresh, action acknowledgement, and transient network failure.
- An empty poll must not clear the current selection or event cursor.
- Loading, empty, offline, stale, not-found, permission, partial, failure, and
  recovery states need explicit terminal representations.
- Every visible shortcut must work in the current context or be absent.

## Expected file ownership

Your implementation should normally be limited to:

- `agentos/tui.py`
- `agentos/tui_app.py`
- `tests/test_tui.py`

Do not edit the web shell, Figma, shared tokens, server routing, or the shared
Build projection concurrently with the Codex integration owner. If the shared
projection is missing a field the TUI needs, report the exact contract gap
instead of patching around it locally.

## Verification and completion

Add focused tests that prove:

- all six Build states and unknown input are total and non-positive by default;
- the TUI consumes the shared Build projection rather than duplicating mapping;
- amber appears only for Needs you;
- sage/green appears only for Finished/accepted truth;
- primary tabs and copy no longer teach Brain or Backlog as product spaces,
  while both remain available under Operator;
- raw Mission vocabulary is confined to the Operator layer;
- action eligibility comes from real server descriptors or existing legal
  contracts;
- raw `SPEC_READY`, `WAITING`, `FAILED`, and `blocked_reason` alone cannot
  create attention or action eligibility;
- acknowledgement is not rendered as completion;
- selected row/tab/context survive refresh;
- decision confirmation names target and consequence;
- terminal output remains bounded at common wide and compact terminal sizes.

Run:

```bash
python3 -m unittest tests.test_tui -q
python3 tools/test_gate.py
git diff --check
```

When Textual is available, inspect the running TUI at a wide terminal and an
80×24 compact terminal. Exercise Builds, Needs you, History, Operator detail,
one decision decline/answer path, refresh, network failure, and recovery.

Deliver a focused commit or draft PR. Do not merge or deploy from the TUI
session; the current shepherd remains the only merger and deployer.

## Definition of done

The TUI is consistent when it feels like the expert terminal view of the same
Agent OS product—not when it visually imitates the web app. A person should see
the same Build state, the same reason attention is needed, the same safe action,
and the same proof-backed outcome in either surface, with the terminal adding
diagnostic depth rather than a competing worldview.
