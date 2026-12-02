# Terminal cockpit responsive usability audit

## Evidence

- Wide Builds · 100×32
- Compact Builds · 72×24
- Compact Needs you · 72×24
- Compact History · 72×24
- Compact Operator · 72×24
- [Machine-readable observations](../../../../docs/design/tui-proof/current/observations.json)

The visual harness uses Textual's real app renderer and keyboard bindings over
a deterministic API fixture. It does not claim a terminal screen-reader or
live-service session.

## Findings and disposition

1. **Build state detail clipped at a common narrow terminal size.** The fixed
   five-column table pushed engine and age off-screen at 72 columns. Compact
   tables now preserve state, goal, and age; repository and engine return at
   80 columns and above.
2. **Secondary status displaced actionable state.** Burn and endpoint detail
   consumed the compact status line. Narrow layouts now lead with Needs you,
   building, additional owner work, and event freshness; burn and endpoint
   remain in the wide expert view.
3. **Needs you duplicated one Build.** A decision-backed SPEC_READY Build could
   appear once under Decisions and again under Approvals. Decision mission IDs
   now de-duplicate the secondary collection, and that section hides when no
   additional owner action exists.
4. **Operator placeholders became clipped documentation.** Command syntax and
   repository consequence lived inside long input placeholders. Concise input
   labels now remain visible while one-line section headings carry the expert
   command and first-linked-repository context.

## Verification

- `python3 tools/verify_tui_visual.py` — 10/10 layout, shortcut, and status
  checks PASS with five current SVG/PNG captures.
- `python3 -m unittest tests.test_tui` — 29 PASS.
- `git diff --check` — PASS.
