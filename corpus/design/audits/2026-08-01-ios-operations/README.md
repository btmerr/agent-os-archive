# Native Operations action hierarchy audit

## Evidence

- Before: raw event failure and evidence-first decision
- After: populated action-first Operations
- Accessibility XXL: adaptive Operations hierarchy
- Recovery: missing-missions state

All captures are iOS Simulator evidence, not physical-device proof. The host UI
was locked, so direct touch submission remains an explicit omission.

## Findings and disposition

1. **Owner actions started below the fold.** The decision card expanded
   promises, writable paths, bounds, and engines before showing any legal
   response. Operations now uses the same action-first decision hierarchy as
   the focused Review Build sheet: question, consequence, and actions first;
   exact specification and supporting decision detail remain available through
   native disclosures.
2. **A transient implementation error became dominant product copy.** After
   repeated event-stream failures the screen exposed `event stream:` followed
   by raw transport text. It now says “Live updates are unavailable. Pull to
   refresh.” and clears that episode after a successful event response.
3. **Only the unavailable state was current proof.** The proof set now includes
   both the actionable missing-missions recovery state and a populated
   Operations state with a running goal and owner attention.
4. **Shared status and section labels did not scale with the surrounding
   interface.** At accessibility XXL, `Running`, `Decision`, and `Needs You`
   remained near their default size while the goal and decision copy grew.
   Status badges, section labels, shared actions, the project selector, and the
   goal title now use Dynamic Type roles. Compact badges remain bounded at an
   accessibility size so they qualify the content instead of overtaking it,
   and the goal header stacks its metadata and shows the full standing goal.
5. **Partial data looked self-contradictory.** When the mission-list route was
   unavailable but Brain status still loaded, Operations said missions could
   not be loaded directly above a current Running mission. The recovery banner
   now names the unavailable mission list and explicitly says the independent
   current Brain status remains available below.

## Verification

- Native proof manifest: 81 source-bound simulator captures.
- Focused theme and native contract tests cover the action-first parameter,
  large navigation title, human event-recovery copy, successful clearing, and
  scalable shared operator controls.
- Generic iOS Simulator build: PASS.
