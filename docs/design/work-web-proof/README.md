# Work web rendered proof

Exact browser captures for the current durable Work / Builds / Library
implementation.

The verifier serves truthful fixture records from its isolated localhost API;
the shipped Work modules contain no fixture or proof branches. The captures
exercise the same production HTML, CSS, JavaScript, routing, and API contract
used by the application.

## Captures

| Surface | Desktop 1440 × 900 | Mobile web 390 × 844 |
| --- | --- | --- |
| Work Home | `work-home-desktop-1440x900.png` | `work-home-mobile-390x844.png` |
| New Work composer | `work-home-composer-desktop-1440x900.png` | `work-home-composer-mobile-390x844.png` |
| Work Note | `work-note-desktop-1440x900.png` | `work-note-mobile-390x844.png` |
| Work Note actions | — | `work-note-actions-mobile-390x844.png` |
| Builds | `builds-desktop-1440x900.png` | `builds-mobile-390x844.png` |
| Library | `library-desktop-1440x900.png` | `library-mobile-390x844.png` |
| Accepted Visual detail | `library-visual-detail-desktop-1440x900.png` | `library-visual-detail-mobile-390x844.png` |
| Knowledge provenance | `library-knowledge-provenance-desktop-1440x900.png` | `library-knowledge-provenance-mobile-390x844.png` |

## Gate result

- Fresh independent image-only visual review: **PASS**, no material visual,
  interaction, truthfulness, or anti-slop defect.
- No horizontal overflow at either viewport.
- Compact interactive targets are at least 44 × 44 CSS pixels.
- The product shell and primary Work flow use text labels instead of placeholder
  glyphs or CSS-drawn icon substitutes.
- Work navigation, saved drafts, contextual Ask / Use / Undo, Keep working,
  revision-bound Handle it preview, keyboard use, and two-tab save conflict
  preservation were exercised in a real browser.
- Loading, empty, error, and long-content states were exercised for Work,
  Builds, and Library at both viewports.
- Accepted Visual source Work and Build identities render as 44-point links;
  keyboard activation of source Work reached the canonical route and matching
  title without losing the Library return path.
- Knowledge source Build provenance uses the same 44-point link treatment;
  keyboard activation reached the canonical Build route and matching title.
- Focused Work calibration and visual-history suite: 47 tests passed.
- The full repository gate remains intentionally unclaimed by this focused
  browser proof.

`observations.json` records the exercised interaction and layout observations
for both viewports.
