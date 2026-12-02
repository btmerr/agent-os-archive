# Work overview hierarchy and proof timing

## Findings

For short Work, the projection title and the body of `What we’re working on`
can be identical. Both web and native rendered the title, then immediately
rendered the same sentence again as a section. The canvas representation is
different—it needs the section as a movable card—so the redundancy belongs in
the note/detail adapters rather than the shared Work record.

The same pattern repeated the repository: ANOTHER-REPOSITORY appeared in the native header
or web breadcrumb, then again as a `Where` section. Exact location repetition
added scanning cost without adding context.

The browser harness compounded the issue by naming a screenshot `note-*` after
the interaction had already navigated into a Build. Once capture moved to the
actual Work detail state, the compact Note/Canvas switch measured only 40
points high, below the product’s 44-point touch-target floor.

A later inspection found a related evidence race: the checked-in compact
Builds overview had captured the content after navigation but before the fixed
Agent OS header painted. The page itself retained the header in the DOM, but
the artifact falsely suggested that Builds alone had no global return path.

The same compact shell and primary Work flow used text symbols and hand-drawn
CSS shapes as if they were a real brand mark, tab icon set, document icon,
create icon, suggestion icon, loading spinner, success icon, and navigation
arrow set. Those approximations were inconsistent with native SF Symbols and
added visual noise without improving recognition.

## Repairs

- Web and native note/detail adapters suppress only an exact, item-free
  `What we’re working on` section that matches the Work title after whitespace
  normalization, plus an exact `Where` section matching the displayed
  repository. Distinct or longer overview and location content remains visible.
- Contextual suggestions remain rendered even when the overview was the only
  section; canvas cards continue to use the complete section model.
- The browser harness now waits for the Work heading, captures and measures the
  note before navigating, and records that layout rather than a later Build.
- Every Work/Build/Library layout observation now verifies that the global
  Agent OS brand remains rendered with a 44-point target; the curated overview
  captures and observations were regenerated from that guarded run.
- The web product shell now uses the established Agent OS wordmark and calm
  text tabs with a strong selected rule. The primary Work flow likewise uses
  human labels (`Create`, `Use`, `Back to Work`, `Close`) instead of decorative
  text symbols. Placeholder glyphs and CSS-drawn icon substitutes are removed;
  the harness rejects their return and checks the header and every compact tab
  as a complete 44-point target.
- Compact Note and Canvas controls now have a 44-point minimum height.

## Current evidence

- Compact web Work detail shows the title and
  breadcrumb repository once, then moves directly to constraints and contextual
  suggestion.
- Compact Work collection
  shows the text-tab product shell and selected Work rule.
- Compact New Work composer
  shows the explicit list-first disclosure and text-labeled Create action.
- Desktop New Work composer
  shows the same hierarchy without relying on a symbol-only control.
- iPhone Work detail shows the
  title and repository once, followed by constraints and Workspace.
- iPad Work split view preserves
  the selection/detail workspace with the same concise hierarchy.
- Accessibility XXL Work detail
  was explicitly refreshed after visual inspection found that the prior image
  still depicted the removed duplicate even though the aggregate source digest
  had been advanced.
- The full desktop/compact Work browser harness passes with truthful home,
  composer, note, Canvas, Build, and Library screenshots, visible global header,
  icon-substitute rejection, and touch-target measurement; the focused Work
  calibration and visual-history suite is 47 tests green.

Native evidence is simulator-only. Direct touch and physical-device behavior
remain explicitly unclaimed.
