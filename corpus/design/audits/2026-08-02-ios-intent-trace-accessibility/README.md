# iOS Build intent trace — Accessibility XXL

Date: 2026-08-02

Surface: native iPhone Builds → Build → Intent trace

Authority: Work / Builds / Library design system, current iPhone Build frames,
and the server-projected intent-trace contract

Capture: iPhone 17 Pro simulator, iOS 26.5, schema fixture `M-WORK-1`

## Verdict

The intent trace now keeps the accepted Build goal, recorded source, file
paths, and claim states readable at Accessibility XXL. Long values use the
full row width under quiet labels; exact paths stay monospaced and selectable.
The standard content-size layout remains compact.

## Flow and evidence

1. **Open intent trace from its Build — healthy.** The screen shows the exact
   accepted goal and recorded source supplied by the Build projection.
2. **Read recorded interpretation — repaired.** Before the change, native
   `LabeledContent` enlarged labels until they competed with the long values,
   while the values rendered in a pale secondary style. After the change,
   labels are secondary captions and full-width values use primary text.
3. **Expand affected files — repaired.** Tapping **Affected files** reveals the
   exact planned and observed path. Path labels are quiet, paths remain
   monospaced/selectable, and Verification, Review, and Outcome claim states
   use the same large-text label/value hierarchy.
4. **Inspect missing links and trace gaps — healthy.** Tapping **Missing links**
   reveals criterion-specific evidence, review, and outcome gaps. The global
   trace gap remains visible and is not inferred away from activity.

## Screenshots

| Evidence | What it shows |
| --- | --- |
| 01-before-interpretation.png | Current-run baseline: oversized labels and pale long-form values. |
| 02-after-interpretation.png | Repaired accepted-goal and source hierarchy at Accessibility XXL. |
| 03-after-criterion-proof.png | Expanded exact paths and stacked claim states. |

## Interaction proof

| Control | Input/action | Observed effect | Resulting state |
| --- | --- | --- | --- |
| Review intent trace | Native navigation from fixture Build | Exact trace projection appears | Intent trace detail visible |
| Affected files | Tap disclosure | Planned and observed `agentos/web/work.js` paths appear | Affected files expanded |
| Missing links | Tap disclosure | Criterion-specific evidence, review, and outcome gaps appear | Missing links expanded |

The complete flow passed at Accessibility XXL and the same disclosure workflow
passed at the standard Large content size.

## Evidence limits

- This is simulator proof, not physical-device proof.
- Screenshots prove visible reflow only; they do not establish VoiceOver
  reading order, measured contrast, or full accessibility compliance.
- Physical-device, VoiceOver, and combined-stack deployment checks remain part
  of release validation.
