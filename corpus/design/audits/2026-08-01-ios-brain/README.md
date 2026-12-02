# Native Brain compact-device audit

## Scope

The current Operator → Brain flow was opened against the disposable product
fixture on the smallest iPhone simulator and the standard iPhone 17e. Fresh
states covered the unread authorization, ordinary proposal and failure turns,
default composer, follow-up delivery, approach change, branch context,
standing-goal editor, goal actions, and accessibility XXL.

## Findings and dispositions

| Finding | Severity | Evidence | Disposition |
|---|---:|---|---|
| The ordinary composer devoted a full-width row to `Send now`, duplicating the send control and hiding more of the conversation on small phones. | P1 | Before | Fixed locally. Default delivery is now a compact 44-point options control beside the message field and send action. Delayed or branched delivery adds a persistent context line only when it changes behavior. |
| Proposal and failure turns repeated `Action · Add Work` immediately after a summary that already said Add Work. The same redundancy existed in command-center web. | P2 | Before | Fixed locally across native, command-center web, and standalone Brain. A distinct action fact is still shown when the summary does not already contain it. |
| At accessibility XXL, the standing-goal header compressed `On` and `Change` into broken syllables in one horizontal row. | P1 accessibility | Fresh simulator inspection | Fixed locally by recomposing large-text controls: state and goal menu stay together, while `Change standing goal` receives its own row. Text is not scaled down. |
| The disposable Brain authorization used a turn ID instead of the fixture Decision ID, so its visible Review decision control could not prove the real destination. | Proof defect | Fixture inspection | Fixed. The authorization now carries the exact disposable Decision ID used by the review surface. Production projection behavior was already canonical. |
| Consecutive Brain turns still rendered as large square cards with a repeated all-caps speaker label and a large Conversation header, making a messaging surface feel like a dashboard feed. | P1 | Prior simulator inspection | Fixed locally with grouped rounded bubbles, compact sentence-case speaker labels, right alignment for owner turns, and distinct full-width authorization plus quiet failure treatments. The redundant section heading is gone. |
| Standing-goal editing used a one-line alert field, visibly clipping a realistic saved goal and leaving no local error state. | P1 | Simulator inspection | Fixed with a focused multiline native sheet, complete prefilled value, disabled-in-flight controls, in-place failure recovery, and success-driven dismissal. |
| Pending authorization repeated the interruption as `Needs You`, `Waiting for you`, and a sentence saying Brain would wait before the Review decision action. The duplication consumed most of an accessibility-XXL viewport. | P2 | Current standard and XXL simulator inspection | Fixed across native and both web Brain renderers. The amber speaker/status treatment identifies the pending state, the consequence remains explicit, and the Review decision action stays local; only the redundant state label is suppressed while the shared payload remains intact. |
| At accessibility XXL, the pending-decision explanation scaled but its local `Review decision` button remained fixed at 15 points, visually demoting the only action. | P1 accessibility | Current accessibility simulator inspection | Fixed. The button now uses the shared scalable narrative-action role, retains its 44-point minimum target, and may wrap naturally instead of shrinking. The current XXL proof was rebuilt and replaced. |
| Failed turns repeated `Couldn’t finish` directly beneath summaries such as `Add Work couldn’t finish`, turning a conversational error into a receipt stack. | P2 | Current standard simulator and web source inspection | Fixed across native, command-center web, and standalone Brain. A state label remains when it adds information, but is suppressed when the summary already names the same state. |
| Centering the first unread authorization left the rounded bottom of the scrolled-off Standing Goal row floating empty below the navigation bar. The orphaned surface looked like broken chrome above the conversation. | P1 | Current standard simulator inspection | Fixed by top-aligning the first unread conversation entry. Owner action remains the initial focus, while unrelated preceding content and partial row backgrounds leave the viewport cleanly. |

## Result

- Compact default composer
- Follow-up delivery
- Current standard iPhone Brain
- Current accessibility XXL Brain
- Current branched approach
- Current standing-goal editor
- Current goal actions

The default path now reads like a messaging interface: grouped turns,
conversation first, one compact compose row, and delivery timing as an optional
tool. Non-default delivery remains explicit before the user types, unread owner
work keeps its distinct Review decision action, and long-term direction is
edited in a form sized for the content instead of an alert.

## Verification and limits

- Native Debug simulator build — PASS.
- Native theme/contract plus Brain server tests — PASS.
- Command-center browser harness — PASS at its desktop and compact viewports,
  including an assertion that a Review Build turn does not repeat
  `Action: Review Build`.
- Current native proof — 81 source-bound captures PASS.
- The goal-actions evidence was recaptured from the current build after the
  pending-authorization copy repair; it no longer carries the superseded
  duplicate `Waiting for you` line.
- Direct Mac UI scrolling was attempted for the large-text goal state, but the
  Mac was locked and could not be operated. Simulator launches, fresh rendered
  captures, SwiftUI layout contracts, and focused tests were used; touch,
  VoiceOver speech order, and physical-device proof remain explicit omissions.
