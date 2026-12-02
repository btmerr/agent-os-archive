# Native Backlog parity audit

## Outcome

The native Operator hierarchy and web command center now use the same Backlog
destination name everywhere, including the web surface-context title. The
iPhone list remains the primary surface, New Idea remains a standard toolbar
action and sheet, and each row now behaves like a conventional summary that
opens a focused Idea detail. The complete selectable text, tags, and one
object-level `Plan Idea` action remain available without making every row a
multi-line form or repeated action panel. Selecting a row now pushes its detail
inside the existing Operator navigation hierarchy, with a standard back button
and trailing disclosure indicator instead of a second modal navigation stack.

## Finding and disposition

| Priority | Finding | Disposition |
|---:|---|---|
| P1 | The web panel and native destination said Backlog, but the native hub originally said Queued Ideas and the web’s persistent surface-context title later retained the same old phrase. The mismatch made one shared destination look like two concepts. | Fixed across native navigation, web panel, surface context, empty copy, and current compact proof while the underlying graph node remains an Idea. |
| P2 | A queued row exposed a lowercase `plan` control without naming its object. | Fixed. The action is `Plan idea`. |
| P1 | Long raw Idea specifications, tag strings, and a repeated Plan action made the Backlog a stack of mini forms instead of a list owners could scan. | Fixed. Rows use two-line proportional summaries plus quiet repository/date metadata; the full selectable record, tags, and `Plan Idea` action live in a standard pushed detail. |
| P1 | Tapping an Idea opened a nested modal `NavigationStack` with a `Done` button even though Backlog already lived in Operator navigation. This broke the expected list-to-detail hierarchy and made the detail feel like a separate task form. | Fixed. The row is a full-width drill-in control with a standard chevron, detail pushes on the existing stack, and the system back button preserves place. The destructive retirement action moved to the detail toolbar overflow. |
| P2 | The pushed detail repeated `Idea` as both its navigation title and the heading immediately above the description. | Fixed. The standard navigation title owns the object identity; the complete selectable description begins without a redundant section label. |
| P1 accessibility | At accessibility XXL, the two-line scan limit cut the Idea off with an ellipsis and could also truncate its project/date metadata. | Fixed. Large-text rows show the complete Idea and wrapping metadata; normal sizes retain the concise two-line scan pattern. The decorative disclosure chevron is bounded so it does not steal reading width. |
| Proof defect | The stored expanded Planning options image had been captured during a transient navigation-toolbar frame and showed blank title/action pills even though the settled screen was healthy. | Replaced with a current settled simulator capture that keeps New Idea, Cancel, and Add visible above the expanded engine controls. |
| P1 accessibility | Successful queue and planning receipts disappeared after an arbitrary three-second timer, potentially while VoiceOver was still reading them. | Fixed. Backlog receipts now persist with an explicit 44-point Dismiss action and stack at accessibility sizes. [Interaction proof](../2026-08-02-ios-backlog-persistent-receipt/README.md). |

## Current evidence

- iPhone Operator hub
- iPhone Backlog
- iPhone Backlog at accessibility XXL
- iPhone Idea detail
- iPad Operator hub
- iPad New Idea sheet
- Compact web Backlog

## Verification

- Generic iOS Simulator build — PASS.
- `python3 tools/verify_ios_proof.py` — 81 current captures PASS.
- `python3 -m unittest tests.test_command_center tests.test_ios_theme tests.test_ios_contract` — PASS.
