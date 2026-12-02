# iOS Build decision review — Accessibility XXL

Date: 2026-08-02

Surface: native iPhone Builds → Build → Review decision

Authority: Work / Builds / Library design system, current iPhone Needs You
frames, and the shared decision contract

Capture: iPhone 17 Pro simulator, iOS 26.5, decision fixture `M-WORK-1`

## Audit scope

This combined UX and accessibility audit covers finding an approval request,
opening it, understanding why the Build is paused, reaching every explicit
choice, expanding the exact specification, dismissing without answering, and
recovering from a failed answer attempt.

## User goal and accessibility target

A person using Accessibility XXL should encounter the action that currently
blocks the Build before secondary Build context, understand that no choice is
automatic, inspect the exact specification, and reach every decision without
content truncation or an irreversible default.

## Strengths

- The review sheet names the decision, risk, question, pause consequence, and
  absence of an automatic choice before any action.
- Approve, Request changes, and Discard Build are explicit buttons followed by
  plain-language effects; destructive action remains visually distinct.
- Exact specification and Decision details use progressive disclosure, so the
  full digest-bound evidence remains available without competing with the
  immediate choice.
- Dismissing the sheet leaves the Build in Needs you. A failed answer preserves
  the same decision and enables one explicit second attempt.

## UX and accessibility risk repaired

The Build summary previously occupied the first screen at Accessibility XXL.
The urgent Needs You section began below it, leaving Review decision obscured
behind the tab bar and undiscoverable to the initial accessibility query.

At accessibility content sizes, the Needs You section now precedes the Build
summary. The question, reason, and Review decision control are visible on the
first screen. Standard content sizes retain the established summary-first
layout.

## Flow and evidence

1. **Open the affected Build — repaired.** Needs You is the first section at
   Accessibility XXL, and Review decision is reachable without an exploratory
   scroll.
2. **Open Review decision — healthy.** The sheet presents the decision label,
   Build title, risk, exact question, pause consequence, and “No option is
   selected automatically” copy.
3. **Reach all choices — healthy.** Approve, Request changes, and Discard Build
   remain in the scroll path with their effects; no choice is preselected.
4. **Expand Exact specification — healthy.** The full promised outcome and
   approval evidence appear without truncation.
5. **Dismiss without answering — healthy.** Done returns to the same Needs You
   Build and the Review decision control remains available.
6. **Recover from answer failure — healthy.** The standard-size workflow keeps
   the sheet open, explains the failed recording, and permits an explicit
   follow-up tap; success returns the Build to Building.

## Screenshots

| Evidence | What it shows |
| --- | --- |
| 01-build-hierarchy-before-after.png | Current-run comparison: summary-first baseline versus the repaired action-first accessibility hierarchy. |
| 02-decision-question.png | Question, risk, and pause consequence at Accessibility XXL. |
| 03-decision-actions.png | Explicit approval and revision actions with their effects in the reachable scroll path. |

## Interaction proof

| Control | Input/action | Observed effect | Resulting state |
| --- | --- | --- | --- |
| Review decision | Tap from the first Accessibility XXL screen | Native review sheet opens | Exact decision question visible |
| Approve / Request changes / Discard Build | Scroll through choices | Each choice and effect becomes reachable | No automatic selection; decision remains unanswered |
| Exact specification | Tap disclosure | Full promised outcome appears | Specification expanded without truncation |
| Done | Tap without choosing | Sheet dismisses | Build remains Needs you with Review decision available |
| Approve after recording failure | Tap, observe error, tap explicitly again | Error preserves decision; second request succeeds | Build changes to Building |

## Evidence limits and verification gaps

- This is simulator proof, not physical-device proof.
- Screenshots establish visible hierarchy and reflow, while the UI tests prove
  the exercised controls and resulting fixture states. They do not establish
  VoiceOver reading order, measured contrast, Switch Control behavior, or full
  accessibility compliance.
- Physical-device, VoiceOver, and combined-stack deployment validation remain
  release work.
