# iPad mini constrained-width audit

## Scope

Work, Builds, the Review Build decision, Library, and Operator → Brain were
opened against the disposable product fixture on an iPad mini simulator. This
is a regular-width stress pass: it exercises the narrowest current iPad split
workspace without treating simulator evidence as physical-device proof.

## Findings and dispositions

| Finding | Severity | Evidence | Disposition |
|---|---:|---|---|
| After selecting an item, Work, Builds, and Library lost the sidebar title, search field, and toolbar actions, leaving a large blank inset above the list. Navigation ownership was asymmetric: the detail column had an explicit `NavigationStack`, while the sidebar relied on `NavigationSplitView`'s implicit container. | P1 | Before · After | Fixed locally across all three consumer workspaces with one explicit navigation stack per split column. Selection and detail remain side by side, sidebar chrome stays present, and detail pushes remain functional. The proof refresh caught and corrected an intermediate stack-removal attempt that restored chrome but broke Intent Trace navigation. |
| Knowledge provenance displayed a raw ISO timestamp (`2026-07-26T18:00:00Z`) in an otherwise human-readable detail view. | P2 | Before · After | Fixed locally. The detail now formats the recorded instant with the user’s locale, calendar, and time zone while preserving the machine value in the model/API boundary. |

## Result

- Work split after repair
- Builds attention and detail
- Adaptive Review Build decision
- Intent Trace push with the sidebar preserved
- Library detail after provenance repair
- Brain form sheet at constrained iPad width

The iPad mini now behaves like a bounded two-column workspace: navigation and
search stay present, the selected item remains visible beside its detail, and
owner decisions use the same action-first hierarchy as iPhone without forcing
phone-style controls onto the wider sheet. Brain remains a focused form sheet
over the current workspace and its compact composer keeps the conversation as
the primary content.

## Verification and limits

- Native Debug simulator build — PASS after both repairs.
- Structural contracts cover all three regular split workspaces and localized
  Library provenance.
- Portrait iPad mini render inspection — PASS for Work, Builds, Review Build,
  Library, and Brain.
- Simulator landscape rotation was unavailable through `simctl`, and the Mac
  UI was locked when direct simulator control was attempted. Landscape,
  hardware-keyboard, direct touch/scroll, VoiceOver speech order, and physical
  iPad behavior remain explicit omissions rather than inferred proof.
