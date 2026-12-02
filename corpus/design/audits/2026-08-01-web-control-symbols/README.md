# Web control-symbol audit

## Finding

The command center and Settings still used typographic characters as control
icons: multiplication-sign close buttons, a left-arrow Settings link, and a
leading bullet in every engine name. Settled state badges and Visual history
also used bullet characters as pseudo-icons or a strength meter. These marks
were inconsistent with the web surface’s otherwise direct, text-led interaction
language.

## Repair

- Modal controls now say `Close` and keep a complete 44-pixel target.
- Settings uses `Back to cockpit` without a decorative arrow.
- Fleet engine names render as names, not bullet-prefixed pseudo-icons.
- Settled state badges use the same readable bracketed label pattern as every
  other command-center state.
- Busy planning and reply rows use their explicit state labels without an
  animated CSS-drawn cursor block.
- Visual-history replay strength is written as its label plus a clear `n of 4`
  value rather than repeated bullet characters.
- Command-center and Work source contracts reject the retired symbol patterns.

## Rendered evidence

- Compact New Idea dialog
- Compact Settings

Both browser harnesses pass with their interaction and minimum-target checks.
