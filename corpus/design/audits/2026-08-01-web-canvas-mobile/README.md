# Compact Work Canvas

## Finding

Canvas used desktop absolute positions and keyboard-only arrow movement at
compact widths. Cards retained 340-point horizontal offsets while each card
expanded nearly to the viewport width, so the mobile view showed clipped card
slivers and implied horizontal panning. Its only instruction told touch users
to use arrow keys. The interaction harness switched Canvas modes but never
captured or measured the rendered Canvas, so this defect remained invisible.

## Repair

At 720 points and below, Canvas now presents the same cards in a vertical
reading-order grid. Cards are fully contained, desktop coordinates remain
preserved in the model, and the compact guidance says arrangement is available
on a larger screen. Keyboard arrangement remains active on larger screens and
is disabled in the compact reading layout. The desktop spatial board is
unchanged.

The browser harness now captures Canvas at desktop and compact widths, measures
overflow and touch targets, verifies every mobile card is fully contained and
vertically ordered, and checks that each viewport receives truthful guidance.

## Evidence

- Before, compact: clipped card sliver and desktop
  keyboard instruction on a touch layout.
- After, compact: three fully contained cards in
  reading order with no page overflow.
- After, desktop: the spatial board and keyboard
  arrangement model remain intact.
- Full Work browser harness — PASS.
- Focused Work calibration suite — 36 PASS.

Direct touch was not available on the locked host. Layout, switch behavior,
state persistence, keyboard binding, and responsive guidance are covered by the
browser interaction harness and focused source contracts.
