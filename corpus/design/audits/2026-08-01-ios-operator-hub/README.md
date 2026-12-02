# Native Operator hub information-architecture audit

## Evidence

- iPhone Operator hub
- iPhone Operator hub · accessibility XXL
- iPad Operator hub

Both captures are iOS Simulator evidence. The launch fixture opens the real
native sheet and does not claim direct touch navigation on the locked host.

## Findings and disposition

1. **The System section was not a system section.** It mixed Backlog, History,
   and Settings, obscuring why someone would choose each destination. The hub
   now groups Monitor and guide (Operations, Brain), Plan and review (Backlog,
   History), and App (Settings).
2. **The gateway and destination used different names.** “Mission History” led
   to a screen titled “History” and drifted from web/TUI naming. The hub now
   uses History while raw mission vocabulary remains inside operator evidence.
3. **The extra grouping needed adaptive proof.** Current iPhone and iPad form-
   sheet captures keep every destination visible with standard native section
   hierarchy and disclosure rows. Settings moves below the first accessibility
   XXL viewport and remains in the standard scrolling List. Direct scrolling
   was not exercised on the locked host.
4. **Decorative row icons harmed large-text readability.** At accessibility
   XXL, the icon and system chevron squeezed `Operations` into an awkward
   hyphenated split. Accessibility sizes now keep the standard navigation row
   and disclosure chevron but omit the redundant decorative leading symbol, so
   the destination name receives the available width.

## Verification

- Generic iOS Simulator build: PASS.
- Native proof manifest: 78 current source-bound simulator captures.
- Focused theme and native contract tests cover the task-based labels and one
  hierarchical navigation stack.
