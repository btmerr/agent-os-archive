# Web Library populated-section parity audit

## Evidence

- Current overview: Visuals and Knowledge from the top
- Populated-only fixture: Knowledge-first compact Library
- Expanded pagination state: older Knowledge appended
- Native parity: iPhone populated Library

The after capture is deterministic browser-fixture evidence at 390×844. It is
not a live-service session.

## Findings and disposition

1. **Web repeated a defect already fixed natively.** An empty Visuals category
   consumed the first useful compact viewport even when Knowledge existed.
   Desktop and compact web now render only populated category sections.
2. **Two category empty states overstated absence.** When neither category has
   content, Library now uses one whole-product “Nothing in Library yet” state.
3. **The visual proof was stale.** The old Work home capture still showed the
   composer open by default, while the current source and harness are already
   list-first behind a conventional New Work button. Fresh harness inspection
   confirmed current behavior before this Library repair.
4. **The replacement Library screenshot was also captured after pagination had
   moved focus below the Visual.** The harness now records the initial overview
   before interaction and a separately named expanded state after loading older
   Knowledge, so one artifact no longer pretends to prove both states.

## Follow-up hierarchy

The subsequent Visual scanability pass keeps both populated categories visible
in the compact overview by collapsing each accepted Visual to its result
summary. Source Work, source Build, proof levels, and technical provenance now
open in the record's detail disclosure; see the [Visual scanability audit](../2026-08-01-web-library-visual-scanability/README.md).

## Verification

- `python3 tools/verify_work_browser.py --out <temporary-proof>` — PASS at
  desktop 1440×900 and compact 390×844, including populated-section and
  whole-Library empty-state assertions.
- `python3 -m unittest tests.test_work_calibration` — 34 PASS.
- `git diff --check` — PASS.
