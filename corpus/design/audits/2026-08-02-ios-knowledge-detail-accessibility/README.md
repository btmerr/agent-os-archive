# iOS Library Knowledge detail — Accessibility XXL

Date: 2026-08-02

Surface: native iPhone Library → Knowledge detail

Authority: Work / Builds / Library design system; Figma iPhone Library frame
`95:92`

Capture: iPhone 17 Pro simulator, iOS 26.5, schema fixture `K-PROOF-1`

## Verdict

Knowledge provenance now follows the native large-text pattern used elsewhere
in the app: a quiet label above a full-width readable value. The source Build
remains navigable, and technical identifiers remain exact, monospaced, and
selectable. The normal content-size layout remains compact.

## Flow and evidence

1. **Open Knowledge detail — healthy.** The statement and supporting detail
   remain primary and unchanged. The screen is backed by the Library fixture,
   not fabricated presentation data.
2. **Read Source at Accessibility XXL — repaired.** Before the change, native
   `LabeledContent` enlarged labels until they dominated the values; the Build
   action wrapped awkwardly and secondary values became pale and difficult to
   scan. After the change, labels are secondary captions and values occupy the
   full row width. Tapping **View source Build** opens the exact source Build,
   **Ship the Work product**, and Back returns to the Knowledge item.
3. **Inspect technical provenance — healthy with a known viewport limit.**
   Expanding **Technical provenance** reveals source type and the exact
   `E-KNOWLEDGE-PROOF-1` source record. Project and recorded date use the same
   readable hierarchy. The fixed tab bar overlaps the bottom edge of a single
   screenshot, but the Form continues to scroll; the test reaches the content.
4. **Inspect original record — healthy.** Expanding **Original record** exposes
   the server-provided source text and exact kernel idea identifier without
   changing or abbreviating the record.

## Screenshots

| Evidence | What it shows |
| --- | --- |
| 01-before-source.png | Current-run baseline: oversized labels, pale values, and an awkwardly wrapped Build action. |
| 02-after-source.png | Repaired Source hierarchy at Accessibility XXL. |
| 03-after-technical-and-original.png | Exact source record, project, date, and expanded original-record disclosure. |

## Interaction proof

| Control | Input/action | Observed effect | Resulting state |
| --- | --- | --- | --- |
| View source Build | Tap at Accessibility XXL | Build detail opens with the exact fixture title | Source Build is visible; Back restores Knowledge detail |
| Technical provenance | Tap disclosure | Source type and exact source record appear | Technical provenance expanded |
| Original record | Tap disclosure | Original server record and kernel idea ID appear | Original record expanded |

The same navigation and disclosure workflow also passed at the standard Large
content size. The focused iOS contract suite passed 36 tests.

## Evidence limits

- This is simulator proof, not physical-device proof.
- Screenshots support reflow and visible hierarchy findings; they do not prove
  VoiceOver reading order, contrast ratios, or full accessibility compliance.
- Physical-device, VoiceOver, and combined-stack deployment checks remain part
  of release validation.
