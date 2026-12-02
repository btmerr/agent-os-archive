# iOS dark appearance review

## Scope

Current iPhone simulator renders of Work, Build detail, Library Knowledge, and
the Operator Brain conversation. These surfaces cover the primary collection,
the densest action/detail view, provenance-heavy content, and the most custom
conversation UI.

## Findings and disposition

1. **Dark appearance had no current proof.** Four current captures now cover
   the representative native surfaces instead of relying on the older visual
   direction or light-mode screenshots.
2. **Supporting copy looked perceptually quiet in Build detail.** The actual
   approved `ink-dim` token measures 4.76:1 on the dark ground and 4.57:1 on
   dark cards, clearing WCAG AA for normal text. It remains secondary without
   disappearing, so no palette change was justified.
3. **Semantic hierarchy survives the appearance change.** Amber remains
   exclusive to Needs You, red remains recovery/failure, green remains healthy
   Brain authorship, and ordinary text stays neutral. The custom Brain bubbles
   do not collapse into one undifferentiated dark card.
4. **Native materials and navigation remain usable.** The tab bar selection,
   detail back controls, section boundaries, and message composer remain visible
   against the system dark materials. A second Library capture after navigation
   settled confirmed the return control rather than accepting a transient proof
   frame.

## Proof

- `iphone-work-dark.png`
- `iphone-build-detail-dark.png`
- `iphone-library-detail-dark.png`
- `iphone-operator-brain-dark.png`
- `python3 tools/verify_ios_proof.py` — 78 current captures PASS.

## Remaining boundary

This is iOS Simulator evidence, not physical-device or VoiceOver gesture proof.
