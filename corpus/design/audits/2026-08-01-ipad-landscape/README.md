# iPad landscape Canvas audit

## Scope

- Product: Agent OS native iPad app.
- Surface: Work → Canvas in the regular-width split workspace.
- Task: rotate an open Canvas, move the selected section, observe persistence,
  and resize through portrait and back without losing selection or controls.
- Capture tool: macOS Computer Use against Simulator, with `simctl` used only
  to install the exact local build and save source-bound PNGs.
- Fixture: disposable `tools/verify_work_browser.py --serve-only
  --all-build-states`; no live graph mutation.

## Screenshot steps

1. Built the current app for `iPad Pro 13-inch (M5)` and launched the fixture
   Work directly in Canvas.
2. Rotated the running simulator from portrait to landscape with Simulator's
   visible Rotate control.
3. Captured the initial landscape split workspace and compared it with the
   approved responsive Canvas storyboard.
4. Activated the selected section's accessible `Move right` control and
   observed `Saved · Revision 2` from the fixture-backed revision request.
5. Rotated to portrait and back to landscape; the selected section, saved
   revision, Note/Canvas switch, sidebar, and four move controls remained.
6. Captured the settled saved landscape state and added it to the native proof
   manifest as a distinct `2752×2064` device class.

## Result

The landscape recomposition is usable and follows the approved first-slice
contract: primary Work/Builds/Library navigation remains available, the Work
sidebar and Canvas stay visible together, the Canvas switch is bounded, both
section cards remain complete, selection is not color-only, and the four
44-point move controls remain at a stable edge. The direct move produced a
visible pending-to-saved result and survived both orientation changes. No new
layout, clipping, or interaction defect was found in this pass.

The implementation is intentionally less capable than the later approved
Canvas direction: annotations, richer objects, inspection, Pencil handling,
and the Handle it handoff remain later slices under the existing Canvas Idea.
This audit closes only the previously omitted simulator landscape evidence.

## Evidence

Approved storyboard above the settled implementation:

Reference and implementation comparison (image not included)

Initial landscape state:

Initial landscape Canvas (image not included)

Saved state after the direct move and rotation round trip:

Saved landscape Canvas (image not included)

## Limits

- This is iOS Simulator evidence, not physical-device evidence.
- The move used the exposed accessibility control; Pencil drag, hardware arrow
  keys, VoiceOver speech/gesture order, and Stage Manager resizing remain
  unproven on a physical iPad.
- The fixture proves the authenticated revision request and returned state but
  does not create or alter live Agent OS Work.
