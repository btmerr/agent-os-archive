# Standalone web Brain audit

## Outcome

The standalone web Brain now behaves like a focused conversation instead of a
raw operator transcript. It has a conventional centered title and return path,
a compact standing-goal card with a real Change task, distinct owner/Brain and
Needs You conversation surfaces, a direct Review decision action, a simple
message composer, and an explicit delivery selector when a Build is active.

## Findings and disposition

| Priority | Finding | Disposition |
|---:|---|---|
| P1 | Goal management was documentation: the fixed composer explained three command syntaxes and made the owner type one correctly. The page also read the obsolete `standing_intent` shape while current native/server projections use `goal`, so a real goal could render as `None set`. | Fixed. The header reads `goal` with transitional fallback, and Change opens a focused multiline dialog that sends the same `/goal` action used by native while preserving the current value and returning focus. |
| P1 | The transcript had almost no conversational hierarchy; only owner turns had a visual container, authorization looked like ordinary output, and the review link was quiet metadata. | Fixed. Owner, Brain, failure, and full-width Needs You turns have distinct restrained surfaces, with Review decision promoted to a 44 px action and full source detail still disclosed. |
| P1 | The persistent footer mixed a message field with long implementation instructions and gave no local send receipt or delivery timing control. | Fixed. Raw command instructions are removed; the composer reports Sending, Sent, and Message not sent states, preserves failed drafts, and exposes Send now / After current Build / Change approach after Build only when a Build is active. |
| P2 | Compact Brain placed a global `Review decisions` link beside Delivery, wrapping the unrelated task and squeezing the message-timing control even though the pending turn already had a Review decision action. | Fixed. The composer meta row now contains only Delivery; decision review stays with the decision that needs it, and Agent OS remains the global return path. |
| P2 | An unanswered authorization rendered both `Brain · Needs You` and `Waiting for you` immediately before the explicit wait consequence. | Fixed in standalone Brain and the command-center Director. The attention treatment keeps Needs You, the consequence remains, and the duplicate state is omitted only for the unanswered authorization. |
| P2 | Disabled Brain exposed the `AGENTOS_BRAIN=on` environment knob as product copy. | Fixed. It now points to Brain Settings in human language. |

## Current evidence

- Desktop Brain
- Compact Brain
- Desktop standing-goal editor
- Compact standing-goal editor
- [Browser observations](../../../../docs/design/command-center-proof/observations.json)

The production-asset browser harness exercises both viewports, verifies the
current goal, authorization hierarchy, non-duplicated pending state, Review decision action, isolated
active-Build delivery control, absence of raw goal commands, and horizontal fit; opens the
goal dialog with focus and the current value preserved; submits a replacement
and observes focus restoration; then submits an After current Build message and
observes the cleared draft, reset delivery mode, and visible receipt.

## Verification

- `python3 tools/verify_command_center_browser.py` — PASS.
- `python3 -m unittest tests.test_command_center tests.test_brain_server tests.test_brain` — 85 PASS.
