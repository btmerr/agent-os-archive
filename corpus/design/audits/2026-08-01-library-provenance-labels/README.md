# Library provenance parity audit

## Outcome

Knowledge provenance now uses the same human labels on native iPhone/iPad and
the Work web Library. When the record identifies a source Build, both surfaces
now provide a standard route back to that Build instead of exposing its ID as
inert copy. The API remains unchanged and exact source text remains available
through `Original record`.

## Finding and repair

| Priority | Finding | Disposition |
|---:|---|---|
| P2 | Native Knowledge detail exposed raw transport values such as `manual` and lowercase creator identifiers such as `brian`. Web already rendered the same record as `Added manually` and `Brian`. | Fixed. Native maps the bounded source vocabulary to the existing web labels and humanizes creator values, including the special `Agent OS` label. Unknown values fail open as readable words rather than disappearing. |
| P1 | A Knowledge record could name its source Build, but native and web rendered the Build identity as inert provenance. Reaching the evidence required leaving Library and searching again. | Fixed. Native uses a standard `NavigationLink` labeled `View source Build`; web uses a visibly styled 44-point link. Missing Build identities remain static and honest. |
| P2 | Native called the exact graph identity `Source` while web called it `Source record`. | Fixed. Native now uses the same precise `Source record` label. |
| P1 | Native presented the raw source type and long source-record identity inline with the useful source Build, project, and date. Technical provenance again dominated the owner-facing record. | Fixed. Source type and exact source-record identity remain available under a standard `Technical provenance` disclosure; recorded-by, source Build, project, date, and original record remain first-level facts. |

## Current evidence

- iPhone Knowledge detail
  shows `Agent OS`, the conventional `View source Build` row, project and date;
  the exact source type and record identity remain one disclosure away without
  changing the record itself.
- iPad Library split view
  shows the same route in the selection-preserving workspace.
- Compact web provenance
  shows the complete disclosed record and 44-point source Build link.
- Desktop web provenance
  preserves the same record hierarchy.
- `agentos/web/work-library.js` remains the matching web label authority.

The browser harness focuses `View source Build`, activates it with the
keyboard, and observes the canonical Build route and matching title. Native
direct touch remains an explicit simulator omission, not a physical-device
claim.

## Verification

- Generic iOS Simulator build — PASS.
- `python3 tools/verify_work_browser.py` — PASS.
- `python3 -m unittest tests.test_ios_theme tests.test_ios_contract tests.test_work_calibration tests.test_library_api`
  — 128 PASS.
- Simulator evidence only; no physical-device claim is made.
