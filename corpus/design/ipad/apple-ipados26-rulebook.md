---
title: Apple's authoritative iPad design corpus — iPadOS 26 era rulebook
source: web-research agent over developer.apple.com HIG/docs + WWDC 2020-2026 sessions (primary-sourced)
fetched: 2026-07-21
reverify: 180
topics: ipad, ipados26, hig, windowing, menu-bar, pencil, keyboard, swiftui, liquid-glass
status: parked July 2026 snapshot, not refreshed while design work is outside Agent OS (owner ruling 2026-10-31); written against iPadOS 26, so check Apple's current guidelines before relying on a rule
---

# Apple's authoritative iPad design corpus — mid-2026 (iPadOS 26 era)

Scope: designing a pro SwiftUI iPad app (agent-supervision: inbox + evidence
dossier split view, live fleet board, provenance canvas, Pencil markup as
input, dark-first, also runs on iPhone). Primary-sourced from Apple HIG pages,
developer docs, and WWDC sessions (numbers cited). WWDC26 items targeting
iPadOS 27 are flagged.

Canonical session spine: **WWDC25 208** (Elevate the design of your iPad app —
THE iPadOS 26 design session), **WWDC25 282** (Make your UIKit app more
flexible — windowing mechanics), **WWDC25 219/356/323** (Liquid Glass / new
design system / SwiftUI adoption), **WWDC25 256** (What's new in SwiftUI),
**WWDC24 10147** (tab/sidebar), **WWDC24 10214** (Apple Pencil Pro),
**WWDC22 10069/10070** (desktop-class iPad), **WWDC21 10260** (iPad keyboard
navigation), **WWDC26 269/278/203** (next wave).

## (a) The rulebook — 24 checkable rules

### Layout and structure

1. **iPad is no longer "always regular size class."** Any window can be freely
   resized down to a minimum width/height, macOS-style; iPad layouts must
   handle compact width on iPad. HIG Layout: "People can freely resize windows
   down to a minimum width and height, similar to window behavior in macOS."
2. **Defer compact for as long as possible.** "Design for a full-screen view
   first, and only switch to a compact view when a version of the full layout
   no longer fits." Don't collapse the split view the instant a window shrinks.
3. **Test at the system tiling sizes** — halves, thirds, quadrants, on multiple
   devices. Window controls offer these arrangements one press-and-hold away.
   (HIG Layout; WWDC25 208)
4. **Resizing must be non-destructive.** Layout changes from resizing may not
   permanently alter user state; revert when the window returns to its
   original size. (WWDC25 208)
5. **Navigation: sidebar for deep/nested hierarchies, tab bar as the scalable
   default — prefer the convertible pattern.** HIG: "Consider a convertible
   tab bar for adaptive navigation." Implement with
   `.tabViewStyle(.sidebarAdaptable)` + `TabSection` (+ `TabViewCustomization`).
   (WWDC25 208; WWDC24 10147)
6. **Split view discipline:** persistently highlight the current selection in
   every pane that leads to the detail; support drag & drop between panes;
   "account for narrow, compact, and intermediate window widths." (HIG Split views)
7. **Popover vs sheet is decided by size class, not preference.** "Reserve
   popovers for wide views; for compact views… use a sheet instead." Popovers:
   small scope, arrow points at invoking element, one at a time, never covered
   by anything but an alert, never for warnings. (HIG Popovers)
8. **Sheets on iPad: prefer page/form-sheet; one at a time; Done never travels
   alone** (pair with Cancel/Back); swipe-to-dismiss with unsaved-changes
   confirmation; Cancel leading, Done trailing. (HIG Sheets)
9. **Toolbar zones are fixed grammar; max ~3 groups; never build your own
   overflow.** Leading = back/sidebar + title; center = customizable items
   (collapse into system overflow); trailing = always-visible, inspector,
   search, More, primary action. "Don't add an overflow menu manually."
   Offer toolbar customization for long-session pro apps. (HIG Toolbars)
10. **Restrict text runs to readable width** (UIKit `readableContentGuide`;
    SwiftUI: cap prose columns with `frame(maxWidth:)`) — dossier text never
    runs edge-to-edge on 13" landscape. (HIG Layout)

### Windowing (iPadOS 26)

11. **Support arbitrary, continuous window sizes — table stakes.** Resizing is
    fluid, "not preset sizes." `UIRequiresFullScreen` deprecated and ignored;
    UIScene life cycle **mandatory in the major release after iOS 26**. Set
    minimum via `windowScene.sizeRestrictions?.minimumSize`; every feature
    reachable at that size. (WWDC25 282; Adopting Liquid Glass)
12. **You don't control — or observe — the multitasking configuration.** React
    only to geometry/size-class changes; use `isInteractivelyResizing` to
    defer expensive relayout until the drag ends. (HIG Multitasking; WWDC25 282)
13. **Window controls (close/minimize/arrange) live at the toolbar's leading
    edge — wrap your toolbar around them.** Don't accept the legacy
    above-the-toolbar compatibility band (permanent vertical cost). UIKit:
    `preferredWindowingControlStyle(for:) -> .unified` + corner-adaptation
    layout guides. Standard SwiftUI toolbars adapt automatically. (WWDC25 208/282)
14. **Documents and parallel work items open NEW windows; give every window a
    descriptive title** (feeds the Window menu's open-windows list). "Apps must
    create new window for each document"; windows persist until deliberately
    closed. But "avoid opening new windows as default behavior" — offer "Open
    in New Window" via context menu; consider pinch-out
    (`UIWindowScene.ActivationInteraction`) to tear a card into a window.
    For this app: each dossier/mission is a legitimate auxiliary window; the
    fleet board is the primary window. (WWDC25 208; HIG Windows)
15. **Save/restore everything, always.** "Your app always needs to be prepared
    to save and restore context." System remembers window size/placement
    across launches; per-scene restoration must match. (HIG Multitasking)

### Liquid Glass (material rules)

16. **Glass is the functional layer, never the content layer.** Never stack
    glass on glass. Remove every custom background on bars, sidebars, split
    views, sheets — they fight the system material and scroll-edge effects.
    (HIG Materials; Adopting Liquid Glass)
17. **Regular variant by default; Clear only over rich media, with the 35%
    dimming rule.** Dark-first apps: mostly automatic — semantic colors +
    vibrant labels on materials, never hand-picked hex on glass. (HIG Materials)
18. **Content flows under the chrome; edges stay legible via scroll-edge
    effects, not tints.** Use `backgroundExtensionEffect()` so content appears
    to continue beneath sidebar/inspector. Toolbar icons monochrome; tint only
    the single primary action. (HIG Toolbars; Adopting Liquid Glass; WWDC25 256)

### Menu bar and keyboard

19. **Ship a real menu bar (new in iPadOS 26) with the full standard skeleton;
    NEVER hide items** — disable instead (spatial memory). Order: AppName,
    File, Edit, Format, View, app menus, Window, Help. Frequency order within
    menus; SF Symbols + shortcuts on common items; View menu lists tabs
    (⌘1…⌘9) and Show/Hide Sidebar. (WWDC25 208; HIG The menu bar)
20. **The menu bar is hidden most of the time — it can never be the only
    path.** Menu = accelerator; UI = source of truth. (HIG The menu bar)
21. **Keyboard shortcuts: standard ones are sacred; Command is your modifier;
    Control is off-limits** (system uses it). Shift = complementary variant;
    Option sparingly. Custom shortcuts only for the most frequent commands.
    (HIG Keyboards)
22. **Focus/arrow-key navigation is for content collections; Full Keyboard
    Access covers controls.** Tab between focus groups, arrows within, Return
    activates. Opt lists in via `.focusable()`; "avoid supporting keyboard
    navigation for controls." Terminal/log panes claim arrows via
    `UIKeyCommand.wantsPriorityOverSystemBehavior` / `onKeyPress`.
    (WWDC21 10260; HIG Keyboards)

### Pointer, Pencil, inter-app etiquette

23. **Pointer: system effects; comfortable hit regions (~12pt padding bezeled,
    ~24pt bezel-less); contiguous bar-button regions; no decorative effects;
    hover may reveal auto-hidden chrome.** Pointer annotations (X/Y readouts
    over a canvas) encouraged. Retest under iPadOS 26's new pointer.
    (HIG Pointing devices; WWDC25 208)
24. **Drag & drop everywhere, multi-fidelity, visible target validity.**
    "People try it everywhere" — always with a non-drag alternative. Payloads
    highest-to-lowest fidelity (native node reference → PDF → PNG → text);
    cross-app drags copy; drops undoable. (HIG Drag and drop)

## (b) NEW in iPadOS 26 — and which older advice is now wrong

The biggest platform break since iPadOS 13 (WWDC25 208, 282, 243, 256, 219, 356):

1. **Mac-like windowing replaced the old multitasking.** Drag handle
   (bottom-right) tears any app into a freely-resizable floating window;
   tiling into halves/thirds/quadrants; system remembers size/placement;
   frontmost window marked by colored controls + shadow.
2. **Stage Manager / Split View / Slide Over as you knew them are gone as THE
   model.** Removed at 26.0; **26.1 brought back a reimagined single-window
   Slide Over; 26.2 restored split-screen drag gestures** (community-sourced:
   AppleInsider/PhoneArena — verify on-device before citing exact gestures).
   Apps only ever see size/size-class changes. Any doc that says "design for
   Split View widths / Slide Over compact overlay" as special modes is stale:
   design for the continuous resize spectrum.
3. **Menu bar on iPad.** Pointer-to-top or swipe-down; centered; no menu bar
   extras; taller rows than macOS (prefer submenu grouping); Settings item
   opens your page in Settings. SwiftUI `.commands {}` now populates it;
   UIKit `UIMainMenuSystem.shared.setBuildConfiguration` (configure once,
   early). Old advice ("iPad has no menu bar; Cmd-hold HUD is the only command
   directory") is obsolete.
4. **New pointer:** precise arrow shape, true 1:1 tracking, no magnetism;
   hover is a Liquid Glass platter that materializes over the control and
   slides between clustered buttons. Supersedes WWDC20's morph/magnetism
   specifics (effect taxonomy + hit regions still stand). Retest your app.
5. **Window controls enter your toolbar** (leading edge; legacy apps get a
   vertical-space-costing compatibility band — adopt inline).
6. **`UIRequiresFullScreen` deprecated/ignored; UIScene mandatory next major
   release; iOS 26 SDK builds stop being letterboxed on future hardware.**
7. **Liquid Glass system:** functional-layer glass, scroll-edge effects, inset
   half-sheets with increased corner radius, action sheets anchored to source,
   concentric corner radii (`ConcentricRectangle`, `UICornerConfiguration`),
   section headers title-case (not ALL-CAPS), search top-trailing on iPad,
   `UIDesignRequiresCompatibility` as temporary opt-out. Pre-2025 specs with
   opaque bars / hard-edged full-width sheets / custom bar backgrounds are
   anti-guidance.
8. **Split view got pro-window behaviors:** user-draggable column resizing,
   first-class **inspector column** (`.inspector` / `Column.inspector`),
   `splitViewControllerLayoutEnvironment` trait.
9. **Document flow: one window per document; descriptive titles.**
10. **WWDC26 / iPadOS 27 preview:** automatic Liquid Glass refinements + user
    transparency slider; `appearsActive` dims inactive-window content; menu
    bars default minimal-icon (`labelStyle(.titleAndIcon)` opts in);
    `visibilityPriority`, `ToolbarOverflowMenu`, `topBarPinnedTrailing`,
    `toolbarMinimizeBehavior(.onScrollDown)`; `swipeActionsContainer`,
    `.reorderable()`, `@ContentBuilder`, `@State`-as-macro (backported iOS 17);
    UIScene requirement lands (WWDC26 278).

## (c) Pencil + keyboard playbook (pro supervision app)

Apple's own pro apps set the precedent (FCP/Logic for iPad): touch is the body,
**Pencil is the precision/expression layer** (Live Drawing, hover-skimming,
automation curves), **keyboard is the throughput layer**. Freeform = canonical
PencilKit canvas + tool picker. Every job doable by touch; Pencil and keyboard
each make a specific job dramatically better.

### Pencil (evidence markup + provenance canvas)

Pencil-primary = marking is the content (mark on contact, zero mode switches);
annotation = marks ride on other content. Dossier markup is
**annotation-as-input**; the provenance canvas approaches primary in markup mode.

1. **Mark on contact** — no "enter annotation mode" button. PKCanvasView with
   `drawingPolicy = .pencilOnly`: fingers scroll, Pencil draws (system-standard
   palm rejection).
2. **Every control must answer the Pencil** — never force a hand-switch to tap
   Approve.
3. **Hover (M2+) = preview, never action.** Show anchor targets as Pencil
   approaches (FCP hover-skim is the sanctioned scrubbing pattern). Don't vary
   with hover height; don't fire from hover; Pencil-only (not pointer).
4. **Squeeze and double-tap: user's setting wins; discrete; non-destructive;
   UI near the tip.** Default double-tap = eraser toggle; custom behavior only
   behind explicit opt-in. Correct use: squeeze → compact palette at tip
   (PKToolPicker positions from squeeze hover pose). Never bind destructive
   acts (delete annotation, reject mission) to Pencil gestures. (WWDC24 10214)
5. **Barrel roll modifies the mark only** — never navigation.
6. **Scribble is a default capability:** every standard text surface accepts
   handwriting; fields stationary while writing; enlarge small fields; custom
   write-anywhere targets via `UIIndirectScribbleInteraction`. (WWDC20 10106)
7. **Markup mechanics:** PencilKit canvas over rendered evidence; pin drawing
   colors when marking over content (Dark Mode must not recolor annotations);
   compact width needs toolbar undo/redo + 3-finger undo; respect handedness.
   **iOS 26 PaperKit** is the packaged markup surface — evaluate before
   hand-rolling. **WWDC26 203** (iPadOS 27): `PKStrokeRecognizer` on-device
   handwriting recognition (recognizedText / indexable / search with bounding
   boxes), stable Identifiable strokes, stroke slicing — the upgrade path that
   makes Pencil notes searchable evidence.
8. **SwiftUI hooks:** `onPencilSqueeze(perform:)`, `onPencilDoubleTap(perform:)`,
   `\.preferredPencilSqueezeAction` (17.5+); PKCanvasView/PKToolPicker via
   representable.

### Keyboard (keyboard-drainable)

1. **Menu bar = the command vocabulary.** File (New Mission Window, Export
   Dossier), Edit (+Find), View (tabs ⌘1…⌘9, Show/Hide Sidebar/Inspector,
   Full Screen), custom **Mission** (Approve ⌘↵, Request Changes, Pause Fleet)
   and **Go** (Next/Previous Needs-Attention), Window (+ open-window list),
   Help. Disabled-not-hidden.
2. **Every menu action also lives in the visible UI** (menu bar hides
   full-screen; keyboardless users exist). `discoverabilityTitle`s must stand
   alone in the Cmd-hold HUD.
3. **Focus loop:** inbox + fleet board are focus groups; Tab hops inbox →
   dossier → inspector; arrows within lists; Return opens; `defaultFocus` on
   inbox at launch. Don't make Approve arrow-focusable (Full Keyboard Access's
   job). Disable selection-follows-focus where selection mutates.
4. **Log/console panes claim arrows/Tab explicitly** or the focus engine eats
   them.
5. **Test under Full Keyboard Access** — the accessibility contract for
   controls, distinct from focus support.
6. **Shortcut hygiene:** ⌘ primary, ⇧ inverse, ⌥ power, never Control, never
   Shift+upper-char, one modifier max for dynamic items.

## (d) SwiftUI API map

**Scene structure:** `WindowGroup` (+ `WindowGroup(id:)`/`Window` for fleet vs
dossier windows) · `@Environment(\.openWindow)` · `.commands { CommandMenu,
CommandGroup(replacing:), SidebarCommands(), … }` (drives the iPad menu bar,
iPadOS 26) · `.windowResizeAnchor(.top)` · minimum size via
`UIWindowScene.sizeRestrictions?.minimumSize` (no first-class SwiftUI API) ·
`@Environment(\.appearsActive)` (OS 27).

**Navigation & panes:** `NavigationSplitView` (2–3 column; auto-adapts on
resize; collapses to `NavigationStack` in compact = iPhone parity free) ·
`navigationSplitViewColumnWidth(min:ideal:max:)` · `TabView` + `Tab(value:role:)`
+ `TabSection` + `.tabViewStyle(.sidebarAdaptable)` + `.tabViewCustomization` ·
`.inspector(isPresented:)` + `inspectorColumnWidth` · `.searchable`
(top-trailing on iPad automatically).

**Toolbars & chrome:** `.toolbar { ToolbarItem(placement: .topBarLeading/
.topBarTrailing/.primaryAction/.secondaryAction/.status/.bottomBar) }` ·
`ToolbarSpacer(.fixed/.flexible)` (26) · secondaryAction feeds system overflow ·
Liquid Glass: `glassEffect(_:in:)` · `GlassEffectContainer` ·
`.buttonStyle(.glass/.glassProminent)` · `.scrollEdgeEffectStyle` ·
`.safeAreaBar` · `.backgroundExtensionEffect()` · `.tabBarMinimizeBehavior` ·
`ConcentricRectangle()`.

**Adaptive:** `\.horizontalSizeClass` (iPad windows CAN be compact) ·
`ViewThatFits` · `containerRelativeFrame` · `onGeometryChange` · semantic
colors only.

**Input:** Pencil (`onPencilSqueeze`, `onPencilDoubleTap`, PencilKit, PaperKit)
· pointer (`.hoverEffect`, `onHover`/`onContinuousHover`, `UIPointerInteraction`
for canvas crosshairs) · keyboard (`.keyboardShortcut`, `onKeyPress`,
`.focusable()`/`@FocusState`/`.defaultFocus`, `onMoveCommand`; UIKit
`wantsPriorityOverSystemBehavior`) · drag & drop (`Transferable`, `.draggable`,
`.dropDestination`, multi-fidelity via `ProxyRepresentation`/`FileRepresentation`).

**Ambient:** WidgetKit interactive widgets · Live Activities on iPad Lock
Screen (ActivityKit, WWDC23 10184) · App Intents shared with menu commands and
squeeze-remappable App Shortcuts.

**UIKit bridges:** `UIMainMenuSystem` (once, early) · `sizeRestrictions` ·
`UIWindowScene.ActivationInteraction` (pinch-out card → window) ·
`preferredWindowingControlStyle`.

## Sources

WWDC25 208 · 282 · 243 · 256 · 219 · 356 · 323; WWDC26 269 · 278 · 203;
WWDC24 10147 · 10214; WWDC22 10069 · 10070; WWDC21 10260; WWDC20 10640 · 10106;
WWDC23 10184. HIG: Designing for iPadOS · Layout · Multitasking · Windows ·
The menu bar · Split views · Popovers · Sheets · Toolbars · Materials ·
Pointing devices · Apple Pencil and Scribble · Keyboards · Drag and drop.
Docs: Adopting Liquid Glass · UIMainMenuSystem · PencilKit · PaperKit ·
Building a desktop-class iPad app. Post-launch windowing state (26.1/26.2
Slide Over/Split View restorations): AppleInsider · PhoneArena — community-
sourced; verify on-device before citing exact gesture behavior.
