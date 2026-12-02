# Agent OS UI/UX audit index

This is an evidence index, not a second backlog. The append-only graph remains
the canonical backlog; the Idea IDs below are the durable heads. “Implemented
locally” means the current source worktree and proof artifacts contain the
change. It does not mean the graph item should be retired before delivery is
observed.

## Surface coverage

| Surface | Exercised evidence | Current disposition |
|---|---|---|
| iPhone Work / Builds / Library | Native build plus 90 current simulator captures, default, dark appearance, accessibility, first-run, empty, recovery, all-six-Build-state, notification-setup recovery, and smallest-iPhone stress sizes | Primary hierarchy implemented locally. Focused connection, Work creation and recovery, directly exercised cursor-backed older Work/Build loading, review-first Canvas, Build detail/decision/result/recovery, Knowledge provenance and bounded older-content recovery, directly exercised accepted Visual source Work/Build navigation, and long-content layouts are covered. Review Build now has direct simulator proof for disclosures, submission failure, retry, automatic dismissal, and the refreshed server-projected Build state. |
| iPad Work / Builds / Library | Native regular-width portrait and landscape split views, Canvas save/reload/conflict/read-only/offline and accessibility fixtures, iPad mini constrained-width stress, Needs You scope, decision sheet, Intent Trace, and accepted Visual selection captures | Adaptive selection-preserving Work/Build/Library workspaces and the first bounded native Canvas editing slice are implemented locally. Library selection covers both Visuals and Knowledge; Visual details link to their source Work and Build, truncated Knowledge remains recoverable from the sidebar, and the lightweight Note/Canvas choice uses standard iPad control width. Section cards arrange through drag or keyboard controls and persist against the Work revision; Simulator UI rotation and a direct accessibility-control move now prove the landscape recomposition and saved selection. Accessibility sizes reflow into complete reading-order cards with observable coordinates and the same move controls. Physical-iPad drag/Pencil, hardware-keyboard, and VoiceOver interaction proof remain open release evidence. |
| iPhone/iPad Operator | First-run connection, Hub, Operations, Brain, Backlog, History, Settings, New Idea, decision review | Form-first Backlog replaced with a scan-first list, pushed Idea detail in the existing Operator hierarchy, and New Idea sheet; native/web naming is aligned and obsolete Ideas have a history-preserving removal path. Brain uses a compact message composer, non-redundant structured turns, and large-text goal recomposition; first-run and Settings hierarchy/accessibility are repaired locally. Native Backlog retirement, Settings reset, New Idea creation, keyboard dismissal, and long-form scrolling now have direct simulator interaction proof; physical-device and VoiceOver paths stay explicit. |
| Desktop and compact Work web | Deterministic browser fixture at 1440 × 900, 390 × 844, and 320 px stress width | Work / Builds / Library flows pass. Compact Build approval and mobile Canvas hierarchy are repaired and visually captured. |
| Desktop and compact command center | Command-center browser harness plus current screenshots | Selected-mission desktop hierarchy, focused Backlog and advanced-planning capture, natural compact navigation, Settings, standalone Brain conversation/goal/message workflows, structured Director turns, graph list/dense graph, and keyboard paths pass. |
| TUI | Deterministic Textual visual harness at 100×32 and 72×24 plus focused projection, vocabulary, action, and layout contracts | Responsive primary columns, status priority, Decision de-duplication, and concise Operator inputs are implemented locally. No terminal screen-reader or live-service session was available. |
| Push / notifications | Semantic payload, ntfy, APNs, native contract tests, and deterministic permission/registration-failure captures | One server-owned action/reason/consequence/recommendation/affected-goal contract plus honest native permission, APNs registration, and Agent OS device-receipt recovery are implemented locally; 99-test parity group passes. No live delivery proof exists in this session. |

## Canonical parity ideas

| Priority | Graph Idea | Audit status |
|---:|---|---|
| P0 | `01KYWZP3MPB5ND8JBT5ZE7TVJW` · native Work creation | Implemented locally with simulator interaction proof for validation, cancel, transient/auth/offline recovery with preserved drafts, idempotent retry, native success, and the matching shared Work/Idea projection. Physical-device and VoiceOver proof remain open release evidence. |
| P1 | `01KYWZP3SD5W1V7DQB8NY48VB3` · native Build detail/actions | Implemented locally with canonical detail, native decision sheet, guarded result action, Needs You iPad scope, Intent Trace, refresh/error contracts, human action labels, and representative visual coverage of all six Build states. Direct simulator interaction now proves both disclosures, failure-preserving retry, answer submission, sheet dismissal, and the refreshed resulting Build state. Physical-device taps remain release evidence, not a known code defect. |
| P1 | `01KYWZP3Z34FA9EZPDPCTT0W2G` · Library disclosure/provenance | Implemented locally with summary-first Knowledge, accepted Visual navigation, directly exercised native source Work/Build links, Knowledge source Build navigation, disclosed technical provenance, iPhone captures, typed iPad split selection, and web keyboard activation. |
| P1 | `01KYWZP44FH7VR9DRY846PT9TY` · interaction proof | Substantially implemented locally: web Work harness passes; command center and Settings harnesses pass; native manifest validates 90 captures and focused interaction tests cover Work creation/recovery, Review Build failure/retry/result, Settings reset, New Idea creation/scrolling, Work/Build pagination, Library source links, Backlog retirement, representative dark appearance, all-six-Build-state coverage, notification setup recovery, accessibility consumer/Operations/Backlog/History/Canvas/form hierarchy, and direct iPad landscape rotation plus Canvas movement. Physical-device and VoiceOver gesture proof remain explicitly omitted. |
| P1 | `01KYX4HQRFHGDPW80FFXNBS4XA` · consumer titles | Implemented locally as one deterministic server projection used by Work, Builds, Library, Brain, attention, native clients, compact/desktop web, and push. Raw source remains in detail/operator evidence. |
| P1 | `01KYX4XGX1S2SF6AQ86D51C879` · structured Brain turns | Implemented locally across server projection, operator web, and native iOS. Long/failure/pending/authorization/answered/superseded/sparse fixtures keep source detail while removing raw action identifiers from primary copy. |
| P2 | `01KY8MEZT0JF98PK5T52N917TP` · iPad first-class workspace | The bounded selection-preserving attention/detail workspace is implemented locally. The Idea’s physical-iPad completion condition remains unsatisfied. |
| P2 | `01KYY0DB65KNEF583799F6M0JZ` · native iPad Work Canvas editing | First bounded slice implemented locally: real section cards, Note/Canvas switching, drag and selected-card keyboard controls, bearer-authenticated revision persistence, reload, and distinct read-only/offline/conflict recovery are simulator-proven. Physical iPad/Pencil/keyboard interaction and later object/annotation slices remain open evidence and scope. |
| P2 | `01KY0R7GJ2QECZ5359YKD6KFXM` · accessible graph and current native proof | Accessible synchronized list mode, dense/error/empty/reduced-motion browser proof, and regenerated native proof are implemented locally. The old five-tab premise has been superseded by the current three consumer tabs plus Operator hierarchy. |
| P0 | `01KY8STQW41FHN6MC41HW41337` · semantic notifications | Payload/action semantics are implemented locally across attention projection, web, native contracts, ntfy, and APNs. Denied permission, APNs registration failure, and failed authenticated device receipt now have explicit native recovery. Live remote delivery and withdrawal receipts remain open under this existing Idea. |

## Newly found and fixed during this pass

- Compact Build approval action buried below a raw goal and multi-screen exact
  specification: [before/after audit](../2026-07-31-build-decision-compact/README.md).
- Web/native decision labels drifted (`revise`, `discard`): aligned to Request
  changes and Discard Build while preserving API values.
- Incomplete Build specifications became hidden by progressive disclosure:
  fail-open presentation restored, approval remains disabled, and missing
  network/timeout values remain visibly `Not recorded`.
- The command-center proof leaked the desktop Backlog POST into the compact
  fixture and generated a fake duplicate: fixture state now resets per
  viewport.
- The live TUI exposed an epoch-genesis Decision with no question or legal
  options as owner work, inflating Needs you from one actionable item to two.
  The shared open-decision projection now requires at least one legal answer,
  so immutable product/system Decision records remain history across TUI,
  web, native, and API consumers instead of becoming false attention.
- The native Build decision repeated the compact web priority inversion on the
  smallest iPhone: a full technical evidence pack displaced every answer below
  the first screen, then a naive three-button row wrapped the primary verb.
  [The smallest-device audit](../2026-08-01-ios-small-device/README.md) records
  the action-first disclosure hierarchy and adaptive iPhone/iPad controls.
- Native Brain used a dominant default-delivery row, repeated action metadata
  already present in summaries, and broke standing-goal controls into syllables
  at accessibility XXL. [The compact Brain audit](../2026-08-01-ios-brain/README.md)
  records the compact composer, cross-web redundancy suppression, large-text
  recomposition, corrected Decision fixture identity, and clean top-aligned
  entry to unread owner work without an orphaned Standing Goal row fragment.
- At iPad mini width, asymmetric split-column navigation ownership made Work,
  Builds, and Library drop their sidebar title, search, and actions after
  selection; Library also exposed a raw ISO provenance timestamp. [The
  constrained-width iPad audit](../2026-08-01-ipad-mini/README.md) records the
  symmetric split-navigation repair, preserved Intent Trace push, localized
  date formatting, and Brain sheet inspection.
- Native first run exposed disabled policy tabs, tested saved credentials
  instead of visible drafts, allowed dismissal while unusable, and initially
  overfilled accessibility XXL with setup prose. [The connection audit](../2026-08-01-ios-first-run/README.md)
  records the focused two-field Connect flow, draft-correct testing,
  success-driven entry, and control-first large-text layout.
- The desktop command center stacked a large advanced-planning form and Backlog
  beneath the selected mission, compact navigation clipped bracketed labels,
  All Functions could target hidden panels, and compact Brain squeezed goal
  management into the message row. [The navigation audit](../2026-08-01-command-center-navigation/README.md)
  records the focused object surface, modal planning task, natural five-tab
  navigation, repaired legacy launchers, sticky compact action bar, and focused
  Brain composer. A later desktop pass also separated the narrow Director
  heading from its supporting context and bound that geometry in the harness.
- The same backlog was named Backlog on web and Queued Ideas in the native
  Operator hierarchy, while row actions used an implementation-like lowercase
  `plan`. [The native parity audit](../2026-08-01-ios-backlog/README.md) records
  the shared Backlog label and object-specific Add idea / Plan idea actions.
- Native Backlog still rendered every long raw specification, tag string, and
  Plan action directly in the collection, so one Idea consumed the visual
  weight of a form and the list could not scale. Its first detail repair then
  introduced a second modal navigation stack with a `Done` button inside the
  existing Operator stack. The same audit now records two-line proportional
  summary rows, standard disclosure affordances, and a pushed detail that
  preserves complete selectable text, project metadata, one object-level Plan
  action, system back navigation, contextual overflow actions, and no repeated
  `Idea` heading beneath the navigation title.
- Compact web Backlog retained the same mini-form problem after its creation
  sheet was repaired: every Idea repeated Start planning, Planning options,
  More actions, tags, and full metadata, and the shortened list exposed a
  duplicate All Functions launcher. [The web Backlog scanability audit](../2026-08-01-web-backlog-scanability/README.md)
  records bounded summary rows, accessible action detail, preserved expert and
  retirement workflows, explicit Show/Hide states for both secondary
  disclosures, and System-owned legacy functions.
- The standalone web Brain still exposed goal management as three command
  syntaxes, read a stale goal field, rendered authorization like ordinary
  transcript output, and mixed a long implementation hint into the fixed
  composer. [The standalone Brain audit](../2026-08-01-web-brain/README.md)
  records the focused goal editor, conversation hierarchy, action-first
  authorization, delivery timing, local receipts, and desktop/compact browser
  interactions.
- Compact web Library rendered every accepted Visual's source Work, source
  Build, three proof levels, and provenance directly in the collection, so one
  result displaced Knowledge from the first viewport and diverged from native
  list/detail behavior. [The Visual scanability audit](../2026-08-01-web-library-visual-scanability/README.md)
  records bounded accepted-result summaries, complete disclosed detail, and
  fresh desktop/compact overview and detail proof.
- The iPad Work Note / Canvas segmented control stretched across almost the
  entire detail column, giving a two-option view choice banner-like weight.
  [The iPad view-control audit](../2026-08-01-ipad-work-view-control/README.md)
  records a regular-width-only 480-point cap and refreshed split-view proof.
- A residual native Intent Trace heading still said `Accepted criteria`, and
  legacy operator actions mixed lowercase button labels and text status glyphs
  with the app's native conventions. [The language-conventions audit](../2026-08-01-ios-language-conventions/README.md)
  records neutral criterion language, title-cased actions, semantic SF Symbols,
  one neutral Work revision-history row, and rebuilt Settings/Work simulator
  renders including accessibility XXL.
- The command center's History, Graph, and System launchers still targeted the
  retired page shell, and History detail remained hidden even after its request
  completed. [The History navigation audit](../2026-08-01-web-history-navigation/README.md)
  records focused command-center routing, one-control result rows, localized
  time, a visible touch disclosure, keyboard-opened story-first detail, and
  desktop/compact browser proof.
- Native Settings repeated the selected segment as an all-caps page heading,
  exposed raw lowercase policy values, and described the Brain section as only
  a model choice. [The Settings audit](../2026-08-01-ios-settings/README.md)
  records the simplified hierarchy, human enum labels, corrected description,
  control-first accessibility layout, a stateful repository disclosure, and
  recapture of stale or clipped Connection, Automation, and Brain evidence.
- Populated native History ignored canonical displayed states, exposed
  indistinguishable truncated mission IDs, dropped compact-projection project
  metadata, clipped mono titles, and duplicated loaded-count copy. [The History
  audit](../2026-08-01-ios-history/README.md) records the title-first rows,
  canonical settled states, complete metadata, and separate recovery proof.
- Native Library gave empty categories the same visual weight as useful
  content, putting a large empty Visuals card ahead of available Knowledge.
  [The Library section audit](../2026-08-01-ios-library-sections/README.md)
  records populated-only sections and a whole-Library empty state.
- Accepted Visual rows in the native Library could neither navigate on iPhone
  nor participate in iPad split selection; after that repair, source Work and
  Build were still inert labels across native and web. A later simulator pass
  caught that compact value links still lacked their matching typed destination
  and therefore rendered every Library row disabled even though the proof-only
  binding could open details. [The Visual navigation audit](../2026-08-01-library-visual-navigation/README.md)
  records the registered cross-category destination, standard source
  destinations, 44-point web links with keyboard activation, quiet technical
  provenance, and representative iPhone/iPad simulator evidence.
- Native and web Library discarded the API’s truthful truncation flag, making
  a 50-record page look complete. [The Library pagination audit](../2026-08-01-library-pagination/README.md)
  records the bounded Load older path, retained-content failure recovery,
  desktop/compact browser interaction, and corrected iPhone/iPad renders.
- Native Work and Builds discarded their existing API cursors even though web
  already supported older pages. [The native cursor pagination audit](../2026-08-01-ios-work-build-pagination/README.md)
  records cursor-preserving append behavior, retained-content recovery, and
  first-page/expanded iPhone plus selection-preserving iPad evidence. A later
  proof review replaced an unstable iPad frame with a settled capture retaining
  title, search, scope, selection, Operator access, and the older-page control.
  Web now uses the same truthful `Load older` action label as native for both
  cursor-backed collections.
- Native Operations put technical evidence ahead of every owner action and
  exposed raw event-stream transport failures as dominant product copy. [The
  Operations audit](../2026-08-01-ios-operations/README.md) records the
  action-first decision hierarchy, human pull-to-refresh recovery, self-clearing
  event errors, and separate populated/recovery proof.
- The native Review Build sheet's decorative consequence icon squeezed a vital
  sentence into a narrow column at accessibility XXL and displaced its owner
  actions. [The small-device decision audit](../2026-08-01-ios-small-device/README.md)
  records the large-text-only icon removal, full-width consequence copy, and
  refreshed simulator evidence without changing the decision semantics.
- Direct Review Build interaction found that a successful answer refreshed the
  shared store but left the independent Build detail loader on stale Needs you
  content. The product sheet now dismisses only after a recorded answer and
  reloads its underlying Build on dismissal. A focused XCUITest proves both
  disclosures, forced failure with retry, authenticated submission, automatic
  dismissal, and the resulting server-projected Building state.
- The terminal cockpit clipped secondary columns and status content at 72
  columns, duplicated decision-backed Builds in Needs you, and used oversized
  input placeholders as documentation. [The responsive TUI audit](../2026-08-01-tui-responsive/README.md)
  records the adaptive columns/status, de-duplicated attention, concise
  Operator inputs, and actual Textual renders of every primary tab.
- Compact web Library repeated the native empty-category defect by putting a
  large empty Visuals panel before useful Knowledge. [The web Library parity
  audit](../2026-08-01-web-library-sections/README.md) records populated-only
  sections, a whole-Library empty state, and fresh desktop/compact harness
  verification.
- Compact web Settings placed long policy documentation ahead of every control,
  making simple adjustment require multi-screen scanning. [The compact
  Settings audit](../2026-08-01-web-settings-compact/README.md) records
  control-first rows with optional details, unchanged desktop density, and
  expanded hierarchy assertions in the isolated browser harness.
- The native Operator gateway classified Backlog and History as System and
  called the latter Mission History despite a History destination. [The
  Operator hub audit](../2026-08-01-ios-operator-hub/README.md) records
  task-based native sections, aligned naming, large-text rows without
  decorative-icon pressure, and refreshed iPhone/iPad form-sheet proof.
- Native Settings scaled policy headings and help at accessibility XXL while
  leaving the policy value menus and repository disclosure at fixed 14–15 point
  type; a long value could then shrink again to preserve one line. [The
  Settings audit](../2026-08-01-ios-settings/README.md) records semantic scalable
  control type, large-text wrapping, and removal of scale compression.
- Native Settings recovery evidence still displayed retired all-caps
  Automation and Brain headings. The same Settings audit records fresh
  missing-policy simulator frames with the current single-heading hierarchy,
  human unavailable copy, and local Try Again action.
- The saved Connection-error frame also inherited a transient simulator view
  position that hid Settings navigation. A clean-install rerun now proves the
  current title, section picker, error feedback, and repository disclosure in
  one stable state; the defect was evidence state, not product code.
- Native Work detail rendered the same constraints twice: once in the server-
  projected `What must stay true` section and again in a native-only `Must stay
  true` section. [The Work detail audit](../2026-08-01-ios-work-detail/README.md)
  records semantic de-duplication on iPhone and iPad while preserving distinct
  standalone constraints. A later visual pass also removed oversized bullet
  and success-like checkmark symbols from these requirement rows, leaving the
  native List hierarchy to do the grouping.
- Native Build detail ignored the canonical guarded `result_action` and exposed
  any receipt URL as a client-invented Open pull request action, even when the
  server had not declared a healthy reviewable result. [The Build result audit](../2026-08-01-ios-build-result/README.md)
  records the server-owned action, external-link affordance, and action-first
  Ready to review hierarchy.
- Native Build detail could reuse a displaced list position while replacing its
  loading state, making the `Couldn’t finish` screen hide its navigation,
  object summary, and Recovery heading on entry. [The Build opening-position
  audit](../2026-08-01-ios-build-detail-position/README.md) records a fresh
  per-session detail identity after initial loading, preserved in-place refresh
  position, and top-position evidence across Building, Ready to review,
  Finished, Couldn’t finish, and Stopped.
- Work detail repeated a short Work title and repository as `What we’re working
  on` and `Where` sections on both web and native. The visual harness also
  mislabeled a later Build state as its note screenshot, hiding 40-point
  Note/Canvas controls.
  [The Work overview audit](../2026-08-01-work-overview/README.md) records the
  cross-surface de-duplication, truthful screenshot timing, and 44-point compact
  view controls.
- Compact Canvas inherited the desktop absolute-position board and keyboard-
  only movement, leaving clipped card slivers and unusable instructions for
  touch users. [The mobile Canvas audit](../2026-08-01-web-canvas-mobile/README.md)
  records a reading-order mobile layout, truthful compact guidance, unchanged
  desktop arrangement, and new Canvas screenshots/layout assertions.
- Native Work detail devoted a prominent Workspace card to two inert facts—
  Note and zero Canvas items—even though neither row had an action. [The native
  Workspace metadata audit](../2026-08-01-ios-workspace-metadata/README.md)
  records conditional disclosure: empty metadata is gone, while actual Canvas
  content, references, and accepted context still surface.
- Global Operator navigation was only reachable from Work; Builds and Library
  required a tab detour. Adding the common control exposed a Library split-view
  weakness where late selection could drop sidebar chrome. [The native root
  navigation audit](../2026-08-01-ios-root-operator-access/README.md) records
  global Operator access, stable Library chrome, automatic first-Knowledge
  selection on regular width, and the later separation of Work's Add and
  Operator toolbar items after iPadOS collapsed their shared action group.
- Failed Brain turns still presented their useful reason as a monospace
  `Result` receipt directly beneath a human summary, and the web compact facts
  line used the same implementation-like prefix. [The Brain result audit](../2026-08-01-brain-result-hierarchy/README.md)
  records conversational supporting text across native and web. The same
  visual pass replaced an older Work screenshot captured during an unstable
  search-layout frame with a settled simulator capture.
- Native History could paginate through settled missions but, unlike Work,
  Builds, Library, Backlog, and web History, could not search them. [The
  History search audit](../2026-08-01-ios-history-search/README.md) records
  standard native search over loaded title, displayed state, and repository
  fields with no-results and pagination behavior preserved.
- The saved native History-unavailable frame still showed a retired
  `event stream:` transport prefix despite the current human recovery path.
  [The native History audit](../2026-08-01-ios-history/README.md) records a fresh
  missing-missions fixture run and the corrected Update plus Try Again copy.
- Compact web History permanently narrowed its empty search field with an inert
  Clear button. [The web History search audit](../2026-08-01-web-history-search/README.md)
  records a contextual clear action that appears only for a real query, with
  desktop and compact interaction proof for empty, queried, and cleared states.
- Compact web History detail coerced an absent pull-request URL into the local
  `/undefined` route and displayed a `Draft PR` label with no visible value.
  [The History navigation audit](../2026-08-01-web-history-navigation/README.md)
  records null-safe link normalization and omission of unavailable metadata.
- Engine metadata exposed routing shorthand and an unexplained `?` for missing
  execution selection in compact History, with the same raw phase line in
  native planning rows. [The engine-mix language audit](../2026-08-01-engine-mix-language/README.md)
  records aligned `Planning`, `Execution`, and `Review` explanations and
  truthful automatic/chosen fallbacks across web and iOS.
- Incomplete Intent Trace summaries called specification-bound items `accepted
  criteria` directly beside missing-evidence warnings, which sounded like a
  contradictory success verdict. [The criterion-language audit](../2026-08-01-intent-trace-language/README.md)
  records the conventional `acceptance criteria` term across native and web
  while leaving evidence status explicit and independent.
- Native Knowledge detail let a title-repeating source statement and long
  mission identifier outrank the useful explanation; web used a vague `Full
  record` label for the same evidence. [The Library hierarchy audit](../2026-08-01-library-record-hierarchy/README.md)
  records human detail first and a shared `Original record` disclosure that
  preserves the exact selectable provenance without making it primary copy.
- Native Knowledge provenance still exposed raw `manual` and lowercase creator
  values even though web already humanized the same record. [The provenance-
  label parity audit](../2026-08-01-library-provenance-labels/README.md) records
  shared owner-facing labels and refreshed iPhone/iPad detail evidence. The
  same pass found that a recorded source Build was inert on both surfaces; it
  is now a standard native destination and a 44-point web link with keyboard-
  observed routing to the canonical Build. Native source type and exact graph
  identity now sit behind `Technical provenance` instead of competing with
  the useful Build, project, date, and original-record controls.
- The Idea lifecycle supported retirement through native/web APIs, but neither
  Backlog interface exposed it, so obsolete Ideas could not leave the active
  list. [The retirement parity audit](../2026-08-01-backlog-retirement/README.md)
  records the native detail actions menu, required reason and recoverable alert,
  quiet web disclosure, successful row removal, and retained append-only
  history.
- Native Work detail decoded Canvas state but presented only inert view/item
  metadata. [The iPad Canvas audit](../2026-08-01-ipad-work-canvas/README.md)
  records the first real section-card workspace, shared revision persistence,
  app-relaunch restoration, keyboard-equivalent movement, and explicit
  conflict, read-only, and offline recovery.
- Native iPhone stayed in Note even when the Work selected Canvas and exposed
  only item-count metadata. [The iPhone Canvas audit](../2026-08-01-iphone-work-canvas/README.md)
  records the compact review-first card composition, shared Note/Canvas
  switch, removal of inert metadata, and cross-web/native de-duplication of
  title and repository cards.
- Persisted Canvas Work still appeared as `Note` in the native sidebar because
  the shared summary label described the editable lifecycle instead of the
  saved primary view. The Canvas repair now keeps lifecycle eligibility intact
  while projecting `Canvas` as the truthful view label across list and detail.
- New Work collapsed repository loading, request failure, and a truly empty
  registry into the same inert sentence, leaving Add disabled with no local
  recovery. [The New Work repository audit](../2026-08-01-ios-new-work-repository-recovery/README.md)
  records explicit loading/error/empty states, retry, an in-context repository
  linker that preserves the draft, and refresh coalescing so link success
  cannot leave stale repository state.
- Empty Work and Backlog described creation but made the owner find an
  unlabeled toolbar plus. [The empty-state action audit](../2026-08-01-ios-empty-state-actions/README.md)
  records prominent Add Work and Add Idea actions in the true empty states,
  with standard search no-results behavior preserved.
- Native Brain retained dashboard-like repeated cards after its composer and
  action hierarchy were repaired, and its one-line standing-goal alert clipped
  realistic goals. [The expanded Brain audit](../2026-08-01-ios-brain/README.md)
  records grouped conversation bubbles, distinct authorization/failure states,
  concise large-text speaker labels, and a focused multiline goal editor with
  local retry behavior.
- The current iPad Library proof had valid dimensions and a matching digest but
  showed only system chrome over a blank app window. The Library route itself
  rendered correctly when relaunched against the same fixture; the artifact was
  recaptured in its settled split-view state, and the native proof verifier now
  rejects unusually compressible captures whose decoded content is effectively
  blank.
- An empty Builds tab explained that Builds come from Work but offered no route
  to that prerequisite, leaving a dead end on the primary consumer surface.
  [The empty Builds audit](../2026-08-01-ios-builds-empty-action/README.md)
  records a standard content-unavailable action wired to the shared Work tab.
- Native refresh treated individual Backlog, decision, and planning-job read
  failures as empty arrays whenever another endpoint succeeded. That produced
  false “No ideas” / “Nothing needs you” claims and silently removed work in
  progress. [The partial-load audit](../2026-08-01-ios-operator-partial-loads/README.md)
  records independent loading/error state, retained stale content, and local
  retry without hiding healthy mission data.
- Native planning-job Retry and Dismiss controls discarded action outcomes, so
  a failed request looked like an inert button. The row now reports success,
  informational, or action-specific failure feedback; the original failure
  uses readable supporting type and can wrap instead of being clipped into one
  monospaced line. The failed retry POST is fixture-recorded and captured in
  the partial-load audit.
- The command center’s Backlog panel still labeled the overall surface
  `Queued ideas`, reopening the naming drift that native navigation had already
  removed. The web context title and empty copy now use Backlog, and the current
  compact/desktop browser proof was regenerated.
- The checked-in Work web overview screenshots predated the list-first New Work
  disclosure and still showed the creation form as permanent page chrome. A
  fresh harness run confirmed the current source already uses the conventional
  New Work button with a collapsed composer; the desktop/compact Work, Builds,
  Library, and Note proof images plus observations were regenerated from that
  run so the visual evidence matches the implemented hierarchy.
- Completing the native six-state Build pass exposed state-specific priority
  inversions: finished results and failed-state recovery were below historical
  intent and proof. [The Build-state hierarchy audit](../2026-08-01-ios-build-state-hierarchy/README.md)
  records the action/result/recovery-first order and representative collection
  plus detail renders for all six canonical states.
- Native Build detail decoded the list-only `source_work_id` but discarded the
  detail API's structured `source_work`, so a failed Build told the owner to
  revise Work without offering a path to it. Failed-state recovery now exposes
  a standard **View source Work** destination. A focused simulator interaction
  opens the exact originating Work and proves that recovery does not retry or
  repeat the failed Build automatically.
- Denying native decision notifications silently removed the entire offer,
  making the permission choice look like a vanished feature. [The notification
  permission audit](../2026-08-01-ios-notification-permission/README.md) records
  explicit enabled, denied, error, retry, and direct system-Settings recovery.
- Native APNs registration and the authenticated `push/devices` receipt used
  `try?` and exposed no state, so permission could look like completed setup on
  a device that would never receive a notification. The same audit now records
  registering, ready-only-after-receipt, APNs failure, receipt failure, and
  local retry states with deterministic simulator evidence.
- The checked-in compact Library overview was actually a post-pagination frame
  focused below the accepted Visual. The browser harness now captures the
  initial Visuals-and-Knowledge overview before interaction and writes a
  separately named expanded state after `Load older Knowledge`.
- Web Settings kept `saved · <raw policy key>` in the page header indefinitely,
  so an old edit looked like current page context. Save acknowledgement now
  clears back to a calm settings count after its accessible live-region window,
  and the browser proof waits for that settled state.
- The narrow desktop Director wrapped `Delivery` mid-word and clipped its
  message prompt. The command-center navigation audit now records a stable
  label/select grid and a concise `Message Brain` prompt, with desktop and
  compact browser proof.
- The graph proof captured the whole System hub rather than the focused Graph
  explorer, and Graph, Backlog, and lineage metadata still exposed raw ISO
  timestamps. [The graph focus audit](../2026-08-01-web-graph-focus/README.md)
  records real launcher routing, isolated desktop/compact captures, localized
  dates, and retained keyboard/dense/error-state checks.
- The iPad Builds proof still pictured the retired `accepted criterion` phrase
  after the app had moved to neutral acceptance-criterion language. The real
  rebuilt split view was relaunched against the fixture, recaptured, and
  rebound in the current 81-image source manifest.
- Compact standalone Brain placed a redundant global `Review decisions` link
  beside Delivery, wrapping an unrelated task and squeezing the timing control.
  The Brain audit now keeps review with the pending authorization and gives the
  composer one focused delivery task, matching native hierarchy.
- Pending Brain authorizations repeated `Needs You`, `Waiting for you`, and a
  wait consequence before the same Review decision action. The native and both
  web Brain renderers now retain the attention treatment, consequence, and
  local action while suppressing the redundant state only for unanswered
  authorizations; standard, compact, and accessibility-XXL proof is refreshed.
- Failed Brain turns repeated `Couldn’t finish` directly beneath summaries
  that already said the action couldn’t finish. Native, command-center web,
  and standalone Brain now keep the state only when it adds information; the
  standard iPhone conversation proof is refreshed.
- The compact advanced-planning sheet clipped the selected Plan engine because
  it appended a redundant `explicit` label. Named choices now show engine and
  containment only, while policy-routed choices retain `auto · policy`.
- The checked-in compact Builds overview caught a transient frame without the
  global Agent OS header. The Work overview audit now includes a rendered-brand
  guard for every route, and the curated Work/Build/Library proof set was
  regenerated from the passing run.
- The compact Work web shell used text symbols and CSS drawings as substitute
  brand/tab icons. The same audit now records a quieter text-tab pattern with a
  strong selected rule, full-tab touch targets, and a regression check that the
  placeholder icon classes do not return.
- The same placeholder-asset problem continued inside the primary Work flow:
  document, new-item, suggestion, loading, success, back, close, and submit
  affordances were text symbols or CSS drawings. They now use direct human
  labels and calm text states, the harness rejects every retired placeholder
  class, and fresh desktop/compact captures include the disclosed New Work
  composer rather than only its collapsed state.
- Native shared status chips used Unicode dots, squares, crosses, and a middle
  dot as substitute icons. [The native status-symbol audit](../2026-08-01-ios-status-symbols/README.md)
  records a state-specific SF Symbol mapping, non-duplicative accessibility
  labels, a neutral document treatment for Work Note, and rebuilt iPhone plus
  iPad captures for Work, all six Build states, and settled History. The iPad
  pass also caught and retired evidence from an older installed build.
- The command center and Settings retained typographic close, back, engine, and
  replay-strength symbols after the Work shell cleanup. [The web control-symbol
  audit](../2026-08-01-web-control-symbols/README.md) records direct text labels,
  clear numeric replay strength, refreshed browser captures, and regression
  checks for the retired pseudo-icons.
- Native Operations exposed a Dynamic Type mismatch hidden at normal sizes:
  shared state badges and section labels stayed tiny while surrounding content
  grew. [The Operations audit](../2026-08-01-ios-operations/README.md) now
  records scalable shared controls, a bounded compact-badge role, adaptive goal
  metadata, an untruncated standing goal, and accessibility-XXL simulator proof.
- The same accessibility pass found Brain scaling its pending-decision copy but
  leaving the only local action at a fixed 15 points. The Brain audit now
  records a scalable, naturally wrapping Review decision button and refreshed
  accessibility-XXL simulator proof.
- Large-text Backlog and History rows still applied their normal two-line scan
  limits, hiding most Idea and outcome text and squeezing metadata. Their audits
  now record complete large-text titles, stacked/wrapping metadata, bounded
  disclosure affordances, and current accessibility-XXL simulator proof.
- The consumer Builds and Library collections also kept normal-size line caps
  at accessibility XXL, and Library enlarged a decorative thumbnail into the
  reading column. [The collection Dynamic Type audit](../2026-08-01-ios-collection-accessibility/README.md)
  records full large-text outcomes/descriptions, an omitted decorative Visual
  thumbnail, and fresh Builds/Library simulator proof.
- The same source sweep removed remaining accessibility-size truncation from
  linked repository summaries, related Build titles, decision headings, and
  operator mission titles while preserving their normal-size scan limits.
- Brain’s new-message auto-scroll and the transient decision-arrival outline
  now honor Reduce Motion: content still moves to the correct state, but the
  animated scroll/fade is suppressed when the system preference is enabled.
- iPad Canvas fixed card geometry did not grow with Dynamic Type, truncating
  every section at accessibility XXL. Scaling the whole board removed the
  truncation but created horizontal line-by-line reading, so the final adaptive
  layout reflows only accessibility sizes into complete full-width cards with
  visible coordinates and the same selected-card move controls. Normal sizes
  retain the spatial draggable board. The iPad Canvas audit records the fresh
  accessibility simulator proof and the unchanged input omissions.
- The same iPad accessibility sweep found Build and Visual sidebar rows
  repeating their full selected-object descriptions beside the adjacent detail,
  so a single row consumed most of the master column. The collection Dynamic
  Type audit records a master-detail-specific de-duplication: the sidebar keeps
  identity and state while the full explanation remains beside it. Compact
  iPhone rows are unchanged.
- The iPad landscape workspace had never been directly exercised. [The
  landscape Canvas audit](../2026-08-01-ipad-landscape/README.md) records
  Simulator-driven rotation, a direct accessibility-control move and fixture
  save, selection preservation through portrait and back, and a source-bound
  landscape capture. No new layout or interaction defect appeared in that
  pass; physical Pencil, keyboard, and VoiceOver proof remain separate.

## Current verification

- `python3 tools/verify_work_browser.py` — PASS.
- `python3 tools/verify_command_center_browser.py` — PASS.
- `python3 tools/verify_settings_page.py` — 18/18 PASS.
- `python3 tools/verify_ios_proof.py` — 90 captures PASS.
- Focused consumer product tests — 59 PASS.
- Focused parity/TUI/native contract tests — 99 PASS.
- Focused Brain projection/API tests — 68 PASS.
- Latest native theme/contract plus Brain server slice — 90 PASS.
- Native Review Build disclosures/failure/retry/result XCUITest — 1 PASS.
- Native Settings reset, New Idea creation/scrolling, Work/Build pagination,
  and Library source-link XCUITests — 4 PASS.
- Focused decision/cockpit/TUI projection tests — 46 PASS.
- Focused command-center navigation/parity tests — 24 PASS.
- Latest native theme/contract slice — 84 PASS.
- TUI visual harness — 10/10 PASS; focused TUI tests — 29 PASS.
- Latest Work web calibration/visual-history slice — 47 PASS; full desktop/compact
  Work browser harness — PASS.
- Settings browser/API harness — 18/18 PASS; focused Settings contracts — 7
  PASS.
- Canonical exact-main release gate — PASS for deployed commit `c717b36`.
- `git diff --check` — PASS.

## Remaining evidence, not silently closed

- Physical iPhone/iPad interaction proof where graph acceptance or release
  policy requires it.
- VoiceOver gesture/speech order and hardware-keyboard navigation on a real
  Apple device.
- Live APNs permission, delivery, withdrawal, and authenticated deep-link
  behavior.
- Live APNs/device-receipt failure observation; deterministic simulator state
  and source contracts cover the recovery, but are not mislabeled as an Apple
  transport outage or server receipt observed on a physical device.
- Physical-device native Work creation and VoiceOver interaction proof; the
  simulator now covers validation, cancellation, three failure classes,
  preserved drafts, idempotent retry, native success, and the matching shared
  Work/Idea projection.
- The [native Backlog retirement interaction pass](../2026-08-01-ios-backlog-retirement-interaction/)
  now covers the actions menu, cancellation, required reason, forced failure,
  preserved retry context, successful removal, and resulting collection state
  against a disposable fixture Idea; physical-device and VoiceOver proof
  remain open.
- Direct physical-iPad drag/Pencil movement and hardware-arrow-key operation
  for Canvas; simulator-driven native save/reload and every recovery state are
  covered, but they are not mislabeled as physical-device input proof.
- Universal Clipboard transfer remains unexercised. The
  [native interaction pass](../2026-08-01-ios-first-run-interaction/) now covers
  secure token entry, URL → token Return-key focus, failed connection recovery,
  retry, successful dismissal, and populated Work entry on a disposable
  simulator; physical-device and VoiceOver proof remain open.
