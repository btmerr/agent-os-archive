# Native creation empty states

## Finding

Work and Backlog both exposed standard toolbar add buttons, but their empty
states were passive. Work promised that content would eventually appear and
Backlog told the owner to “Use Add,” forcing them to scan back to an unlabeled
plus icon at the opposite edge of the screen. These are the exact moments when
the primary creation task should be most obvious.

## Repair

- Empty Work now uses the standard native unavailable-state composition with a
  concise explanation and a prominent `Add Work` action wired to the same
  focused sheet as the toolbar plus button.
- Empty Backlog now uses the same pattern with `Add Idea`. Search with no
  matches keeps the conventional search-empty state and does not offer a
  misleading creation action for the current query.
- Toolbar additions remain available for returning users and non-empty lists;
  the primary action is duplicated only in the true empty state.

## Evidence

- Empty Work
- Empty Backlog

Both states were rendered on the current iPhone simulator build. Focused
source contracts bind each prominent button to its existing sheet state, and
the generic simulator build passes.

## Explicit omissions

The locked host prevented literal touch activation of the two buttons. Their
production bindings open the already simulator-proven New Work and New Idea
sheets; this evidence does not claim physical-device or VoiceOver input.
