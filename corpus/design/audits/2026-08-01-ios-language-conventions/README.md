# Native language and symbol conventions

## Outcome

Residual operator-only controls now follow the same native conventions as the
consumer product: action labels use title case, success feedback uses SF
Symbols, and Intent Trace consistently says `acceptance criteria` without
implying that evidence has already succeeded. Neutral Work revision metadata
also no longer borrows a completion symbol.

## Finding and disposition

| Priority | Finding | Disposition |
|---:|---|---|
| P2 | The empty Intent Trace section still said `Accepted criteria` after summaries and empty copy had moved to `acceptance criteria`. | Fixed. The section heading now uses the same neutral specification term. |
| P2 | Legacy mission controls mixed lowercase labels such as `cancel run`, `review draft`, and `override and approve` with title-cased native actions. | Fixed. Visible action and confirmation labels use consistent title case; underlying API verbs are unchanged. |
| P2 | Settings success receipts and mission verification evidence prefixed copy with text glyphs rather than native iconography. | Fixed. Existing colors and accessibility labels remain, with semantic SF Symbols providing the visual state. |
| P2 | A merely loaded Work revision used a checkmark, even though the same screen reserves filled checkmarks and green for a newly saved arrangement. | Fixed. Initial revision metadata uses the neutral revision-history symbol already used in the Work summary; the explicit Saved state keeps its success treatment. |
| P2 | Note mode repeated the same revision in the view bar and summary card, producing a dominant duplicate line at accessibility XXL. | Fixed. Available revision state appears in the view bar only for Canvas, where it is editing context. Note keeps the single summary row; transient save, conflict, and recovery feedback still appears in either mode. Secondary Canvas status uses caption hierarchy. |

## Current evidence

- Native Settings
- iPhone Work detail
- iPad Work split view
- [Intent Trace language audit](../2026-08-01-intent-trace-language/README.md)

The Settings and Work images were relaunched from the rebuilt simulator binary.
The affected operator actions, four verification states, empty criterion
heading, and accessibility labels are covered by focused native contracts.
The changed action states were not tapped on the locked host.

## Verification

- Generic iOS Simulator build — PASS.
- `python3 -m unittest tests.test_ios_theme tests.test_ios_contract` — 84 PASS.
- `python3 tools/verify_ios_proof.py` — 78 captures PASS.
