# Compact web Settings hierarchy audit

## Evidence

- Compact Settings · 390×844
- Desktop Settings · 1440×900
- [Interaction observations](../../../../docs/design/settings-proof/observations.json)

The settings harness uses the rendered production page against an isolated
policy service. It mutates only temporary state and does not prove the live
deployed cockpit.

## Findings and disposition

1. **Mobile put documentation ahead of adjustment.** Long policy descriptions,
   risk notes, defaults, and provenance consumed multiple screens before many
   controls. At 560 px and below, every row now presents key and 44-point
   control first, followed by a standard “About this setting” disclosure.
2. **The desktop expert view should not lose density.** The same semantic
   details remain expanded at wider sizes; a media-query listener keeps the
   disclosure mode correct after resizing.
3. **The interaction proof did not assert hierarchy.** It now verifies the
   compact control precedes the collapsed description, the description can be
   revealed, and the desktop description remains visible, in addition to the
   existing search, filters, reset, validation, CSRF, and control checks.
4. **A completed save left a raw policy key in the global header indefinitely.**
   Save confirmation remains in the polite live region long enough to be read,
   then returns to the calm `52 settings available` overview. The harness waits
   for and asserts that settled state before taking current screenshots.

## Verification

- `python3 tools/verify_settings_page.py` — 18/18 PASS.
- `python3 -m unittest tests.test_settings_page` — 7 PASS.
- `git diff --check` — PASS.
