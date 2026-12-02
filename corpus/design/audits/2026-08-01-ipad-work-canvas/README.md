# Native iPad Work Canvas

## Finding

The native app decoded the shared `content.canvas` revision state but reduced
it to two inert metadata rows: current view and item count. iPad therefore had
no Note/Canvas switch, no visible section cards, no arrangement controls, and
no native persistence or recovery despite the published product direction
making Canvas editing first-class on iPad.

## Repair

- Replaced metadata-only presentation on regular-width Work detail with a
  standard Note/Canvas segmented switch and an actual spatial board of the
  Work’s section cards. The Work selection and search remain present in the
  split-view sidebar.
- Cards support direct drag movement and explicit selection. The selected card
  also exposes 44-point directional buttons with hardware-arrow-key shortcuts,
  so pointer, touch/Pencil, and keyboard paths share one bounded move action.
- At accessibility Dynamic Type sizes, the fixed spatial cards reflow into a
  standard full-width reading-order list instead of forcing horizontal reading
  or clipping enlarged text. Each card exposes its Canvas coordinates and the
  selected card keeps the same four move controls; normal sizes retain direct
  spatial manipulation.
- Movement is clamped to the server’s existing 0…1600 coordinate contract and
  saves the complete bounded arrangement against the exact Work revision.
- Added the missing bearer-authenticated
  `POST /api/agent/v1/work/{work_id}/revisions` twin. Native saves now derive
  actor provenance from the authenticated principal and do not depend on
  browser cookies or CSRF state.
- Save success updates the visible revision. Offline failure keeps the local
  arrangement with Try Again; optimistic conflict keeps it with Reload;
  read-only response reverts the unsaved move, marks every card read-only, and
  disables movement.
- The shared Work projection keeps lifecycle `status: note` for handoff and
  suggestion eligibility but now labels the saved primary view truthfully as
  `Note` or `Canvas`; the iPad sidebar no longer contradicts its selected
  detail after a save or relaunch.

## Evidence

- Saved arrangement shows the
  selected card moved and `Saved · Revision 2` after a real native POST to the
  disposable fixture.
- Relaunched arrangement
  restores the same persisted coordinates without a force-Canvas launch flag.
- Conflict,
  read-only, and
  offline captures show
  distinct, actionable recovery states without silently dropping local work or
  pretending read-only content can save.
- iPad mini keeps the Work
  selection, switch, selected section, horizontally scrollable board, and all
  move controls available at the constrained regular width.
- Accessibility XXL
  shows complete section text, an explicit selected state and coordinates, and
  all four arrangement controls without horizontal line-by-line reading.
- The fixture observed `section-2` move from `(24,244)` to `(24,164)` with the
  exact `digest-work-1`, then returned revision 2. The native API route test
  separately proves authenticated provenance, persisted Canvas content, and a
  typed stale-revision conflict.
- The full desktop/compact Work browser harness remains green after the shared
  fixture gained durable Canvas state.

These are iOS Simulator captures, not physical-iPad proof. Direct locked-host
drag/Pencil gestures and hardware-key presses remain unexercised; the simulator
rig drove the same native move/save transition, while source and build checks
cover gesture, selected-card buttons, and arrow-key bindings. This is the first
bounded section-arrangement slice, not a claim that annotations, assets,
connectors, multi-selection, zoom, or an infinite canvas are implemented.
