# Native iPhone Canvas review

## Finding

The native Work detail had no real Canvas composition on iPhone. Even when a
Work revision selected Canvas, the app stayed in the Note list and reduced the
Canvas to view/item-count metadata. That broke the shared Note/Canvas model and
left mobile users unable to review the visual structure at all.

## Repair

- Added the same standard Note/Canvas switch to compact Work detail.
- Recompose Canvas sections into full-width reading-order cards instead of
  scaling or clipping the iPad spatial board.
- Keep long section content readable and selectable, and state the platform
  boundary plainly: review on iPhone; arrange on iPad or desktop.
- Removed title and repository sections when they exactly repeat the Work
  header/context. The same metadata de-duplication now applies to web and native
  Canvas without changing stable `section-{originalIndex}` position IDs.
- Removed the old native View/Canvas-item metadata rows now that both views are
  real interfaces. References and accepted context remain available in Note.

## Evidence

- iPhone Canvas shows the
  native switch, review guidance, and two meaningful section cards with no
  clipped spatial surface or repeated title/repository cards.
- iPad Canvas uses the same
  filtered stable section identities while retaining spatial arrangement.
- Focused native contracts cover the compact review composition and absence of
  inert Canvas metadata; the desktop/compact web harness covers the shared
  de-duplication and remains green.

This is iOS Simulator evidence. Direct phone touch scrolling and VoiceOver
reading order remain unexercised on the locked host. Precision movement,
multi-selection, and object creation are intentionally absent on iPhone.
