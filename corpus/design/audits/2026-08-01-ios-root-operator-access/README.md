# Native root navigation and Operator access

## Findings

Operator tools are global—Operations, Backlog, History, Brain, and Settings—but
their ellipsis entry existed only on Work. A user in Builds or Library had to
switch tabs, open Operator, then navigate to the task.

During the iPad proof pass, Library also showed available Knowledge beside an
empty detail until manual selection. Applying new toolbar state directly to its
conditional collection exposed a SwiftUI split-navigation regression where a
late selection dropped the sidebar title, search, and actions.

A later rebuilt-app pass exposed a second regular-width regression: grouping
Work's Add and Operator controls into one primary-action toolbar item could
silently retain only Add. This left global Operator access visible in Builds
and Library but missing from Work on the same iPad.

## Repairs

- One consistently labeled Operator action is now present in the Work, Builds,
  and Library root toolbars on iPhone and iPad.
- Work keeps Add as the primary action and Operator as a separate trailing
  action. The two controls no longer share a primary-action group that iPadOS
  can collapse to one item.
- Library keeps compact and regular collections inside stable navigation
  containers so title, search, sidebar control, and Operator access survive
  selection.
- Regular-width Library selects its first filtered Knowledge record as part of
  loading, matching the selection-preserving Builds workspace and avoiding a
  blank detail beside useful content.

## Evidence

- iPhone Builds and iPhone
  Library show the same Operator
  affordance already used by Work.
- iPad Builds preserves Needs
  You scope, selected detail, search, and Operator access.
- iPad Work shows distinct
  Operator, Add, and sidebar controls with the selected Work detail intact.
- iPad Library opens selected
  Knowledge while preserving title, search, Operator access, and detail.
- Generic iOS simulator builds succeed and 78 focused native theme/contract
  tests pass.

The screenshots prove the controls and their bound hub presentation source.
Direct tapping remains omitted because the host GUI was locked.
