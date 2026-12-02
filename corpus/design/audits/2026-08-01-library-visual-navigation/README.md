# Library Visual navigation

## Finding

Accepted Visuals appeared as ordinary native Library rows, but the rows had no
navigation or selection behavior. iPhone users could not review a Visual at
all, and the iPad split workspace could select only Knowledge even though
Visuals appeared first. Once inside the repaired detail, source Work and Build
were still inert labels on native and web, forcing users to leave the Visual
and search for the records that explain it.

## Repair

- One typed Library selection now covers both Visuals and Knowledge across
  compact navigation and the regular-width split workspace.
- The compact `NavigationStack` registers that typed selection as a destination;
  without this matching registration SwiftUI rendered every value-based row
  disabled even though the proof-only binding could still open a detail.
- Visual rows use a standard SF Symbol, accepted state, title, and description;
  they no longer imply a preview asset that the projection does not provide.
- Visual detail leads with the accepted result, then names its source Work and
  Build and reports each proof level independently.
- Source Work and Build use standard `NavigationLink` rows on iPhone/iPad and
  conventional hash-route links on web. Missing identities remain honest,
  static `Not recorded` values rather than false navigation.
- Web source links meet the 44-point interaction minimum and retain visible
  link styling and focus behavior.
- Acceptance time remains human-readable. Visual ID, digest, Work ID, and Build
  ID remain available under `Technical provenance` instead of dominating the
  review.
- iPad automatically selects the first visible Visual when one exists, while
  the existing Knowledge fallback and search behavior remain intact.

## Evidence

- iPhone Visual detail
- iPad Visual selection
- Compact web Visual detail
- Desktop web Visual detail

The deterministic Library fixture now includes one representative accepted
Visual with source and mixed proof states. The full desktop/compact Work
browser harness passes with the same projection: it focuses the source Work
link, activates it with the keyboard, and observes the canonical Work route
and matching heading. The native simulator build succeeds and both refreshed
captures visibly expose the source-row chevrons.

A later simulator collection pass specifically verified the enabled state of
both compact row categories. The previously gray Visual and Knowledge links
now use the ordinary primary-label hierarchy and retain their disclosure
chevrons.

## Explicit omissions

The locked host prevented a direct touch tap on the Visual or its new source
links and VoiceOver speech inspection. The simulator launch binding exercised
the Visual destination and iPad selection state, while source-link behavior is
covered directly in the web keyboard harness and structurally in the compiled
native destination. This is not physical-device evidence. No visual preview is
shown because the shared projection exposes artifact metadata, not a preview
URL or image payload.
