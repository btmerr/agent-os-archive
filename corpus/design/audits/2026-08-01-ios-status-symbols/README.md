# Native status-symbol audit

## Finding

The shared iOS status component rendered Unicode dots, squares, crosses, and a
middle dot as substitute icons. Color and labels preserved the meaning, but the
symbols looked typographic rather than native and drifted from the app’s SF
Symbol navigation and action language.

## Repair

- `StateStyle` now maps every operator state to an SF Symbol as well as its
  canonical label and color.
- Attention uses `exclamationmark.circle.fill`; successful settled states use
  `checkmark.circle.fill`; failures use `xmark.circle.fill`; superseded and
  cancelled states use `minus.circle.fill`; active and waiting states use
  state-specific system symbols.
- Symbols are hidden from VoiceOver and the complete semantic state label is
  exposed once, so the visual cue does not duplicate speech.
- A source contract rejects the retired Unicode glyph mapping.
- Consumer Work and Build rows now distinguish state meaning too: Note is a
  neutral `doc.text`, Building uses `play.circle.fill`, Ready to review uses a
  checkmark outline, and unknown labels no longer fall through to a green
  success dot.

## Rendered evidence

- All six Build states
  shows active, attention, success, failure, and neutral state cues in one
  collection.
- Work collection shows Note as
  neutral document context rather than a green success state.
- iPad Work split proves the
  same neutral Note meaning in the persistent sidebar and selected detail.
- Operator History shows
  Merged, Superseded, and Failed using native symbols in the shared status chip.

## Verification boundary

The generic iOS Simulator build passes and representative iPhone and iPad
surfaces were recaptured from the rebuilt app against the deterministic fixture
server. The iPad recapture caught and replaced an older installed build whose
green Note dot no longer matched the current semantic component. VoiceOver
speech and physical-device rendering remain unclaimed.
