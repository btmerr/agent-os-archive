---
title: Agent OS native macOS companion specification and staged delivery program (PX06)
source: repo synthesis against commit ff5c76e883e7 with corpus references linked inline
fetched: 2026-10-30
reverify: 30
topics: macos, native-desktop, companion, accessibility, notifications, offline, install, responsiveness, planning
kind: research
corpus_status: current
applies: planning
---

# Native macOS companion for Agent OS

## Purpose

PX06 ("[P2] PX06 — Build and qualify the native macOS Agent OS companion", graph Idea `01M3TCFRT46122Z0P68T0H5MNP`, recorded in the [backlog receipt](2026-09-30-agent-os-product-experience-assets/backlog-review-receipt.json)) asks for a real Mac companion. The companion is not a web wrapper and not a general-purpose IDE. This document gives a planner enough to turn each stage into one approved mission without re-reading the codebase. It names the code to reuse, the behavior each stage must prove, the supported toolchain, and the owner decisions that remain open.

This is a planning document. No macOS target, Swift source or Xcode project exists for macOS at commit `ff5c76e883e7`; the only native app root is `apps/ios`. **This document claims no tested macOS behavior.** Every macOS behavior below is a requirement that a later stage must prove.

The five PX06 acceptance checks used throughout are:

| Check | Required evidence |
| --- | --- |
| AC1 Core journey and handoff | Project windows navigate Work, Builds, Needs you and Library; a user can review and decide; local context (files, folders, repository path) can be handed to Work; a system notification or `agentos://` link opens the exact object; work started on iPhone or web can be resumed on the Mac. |
| AC2 Native behavior and accessibility | Menu commands, keyboard shortcuts, multiple windows, state restoration, VoiceOver, Full Keyboard Access, text size, Increase Contrast and Reduce Motion are proven with XCUITest and accessibility audits. No claim of parity with web wrappers. |
| AC3 Offline, stale actions and denied access | Device connection status is always visible. Offline state is labelled stale, not success. A stale or revoked action is refused at execution time and refreshed. Revoked or denied credentials leave no usable token. |
| AC4 Install, update, uninstall and evidence | A clean install, an in-place update that preserves settings, an uninstall that removes the Keychain token and app data, and a recovery after a failed update are each proven, with retained evidence per build. |
| AC5 Responsiveness qualification | Client launch, input acknowledgment, list scrolling and window opening meet stated budgets on the supported Mac. Agent completion time is measured and reported separately from client responsiveness. |

The PX06 Idea body lives in the Agent OS graph, not this repository. These five checks are derived from the acceptance cell for the native Mac step in the delivery document, the native desktop paragraph in the specification document, and the review's responsiveness finding. A planner should compare them with the live Idea before approving Stage 1.

## Deferral reconciliation

The recorded authority defers native Mac. The 2026-09-30 research names that deferral and does not override it:

- [`corpus/research/2026-09-30-agent-os-product-experience-specification.md`](2026-09-30-agent-os-product-experience-specification.md), Visual direction and craft: "The proposed new name and native Mac target are explicit departures requiring their applicable owner/design decisions before release; the current authority still defers native Mac and names the handoff action Handle it."
- The same document, Native desktop and mobile: "The repository contains an iOS client; a native macOS product was not established. Do not count desktop web as native desktop."
- [`corpus/research/2026-09-30-agent-os-product-experience-delivery.md`](2026-09-30-agent-os-product-experience-delivery.md), step 6 Native Mac experience, dependencies: "Stable product API; device/runner identity; shared design language; reconcile the existing native-Mac deferral before implementation".
- The same document, pilot section: "Native Mac, all client platforms, and broad hosted functionality are not universal prerequisites for a customer-operated pilot."

The deferral itself is in the design authority: [`docs/design/DESIGN_SYSTEM.md`](../../docs/design/DESIGN_SYSTEM.md) states "**Native macOS:** deferred; desktop web is the wide-screen target." [`docs/design/work-canvas-builds/README.md`](../../docs/design/work-canvas-builds/README.md) states "Native macOS is intentionally deferred; desktop web is the wide-screen implementation target for this package."

**PX06 owner target.** The owner queued PX06 at P2 to build and qualify a native macOS companion. It provides project windows, keyboard commands, local context handoff, system notifications, accessibility and device connection status. Its only mechanical prerequisite is PX03, shared Work and Build contracts. C03, C05, E18 and E22 are coordination references, not prerequisites ([review](../reviews/2026-09-30-agent-os-product-experience-review.md)).

**Reconciliation recorded here:**

1. Native macOS stays in the full product program. PX06 remains the owner of that outcome. Desktop web stays the wide-screen target for the existing design package until the owner amends the deferral.
2. Native macOS does not block the web and existing-native (iOS) pilot. The pilot's supported-surface matrix lists the Mac as unsupported until Stage 6 qualifies it.
3. Packaging, signing and distribution spend needs its own authorization. This includes Apple Developer Program membership for this purpose, Developer ID signing, notarization, Mac App Store submission and any update-hosting cost. It is listed under Owner decisions as separate and unapproved. No stage below may incur that spend or set up distribution without it.
4. The amendment to the design authority's deferral is itself an owner/design decision (D1). Stages 1–5 may build and test locally with unsigned or development-signed builds before release. They do not edit `docs/design/` unless D1 is recorded and the stage's approved scope names those files.

## Existing basis

| Reference | What it gives | Limit |
| --- | --- | --- |
| `apps/ios/AgentOS/API/APIClient.swift`, `apps/ios/AgentOS/API/MutationKeys.swift` | Bearer-authenticated client for `/api/agent/v1/*` with replay-safe mutation keys. The sources import Foundation only. | Written for iOS; never compiled for macOS. Base URL and token storage assume one server. |
| `apps/ios/AgentOS/Models/Models.swift`, `ProductModels.swift`, `Format.swift` | Codable mission, decision and product models plus formatting. Foundation only. | Decode coverage is limited to the contract fixtures. No macOS compile proof. |
| `apps/ios/AgentOS/Store/AppStore.swift`, `SettingsStore.swift`, `apps/ios/AgentOS/API/Keychain.swift` | Observation-based app state, settings and Keychain token storage. | Single-window phone state model. Keychain access group and sharing behavior on macOS untested. |
| `apps/ios/AgentOSContractTests` (target in `apps/ios/project.yml`) with `Fixtures/` | Logic-only decode tests for valid and deliberately broken payloads, plus Sendable checks. Driven by `tools/verify_ios_contract.py`. `tests/test_ios_contract.py` detects fixture drift. | Runs on an iOS Simulator destination only. Covers `/missions` and `/decisions`, not Library or notifications. |
| `apps/ios/AgentOSUITests` (target in `apps/ios/project.yml`) | XCUITest patterns for work creation, decisions, deep links, recovery and repository switching. | iOS-only UIKit and touch interactions. These are patterns to follow, not reusable tests. |
| `apps/ios/AgentOS/Push/PushRegistration.swift`, `apps/ios/AgentOS/Theme/` | Push permission and registration flow, and generated tokens from `tools/gen_ios_tokens.py`. | Imports UIKit and `UIApplicationDelegate`, so it needs an AppKit counterpart. Tokens come from the transitional native appendix, not a Mac mapping. |
| `agentos/server.py` | `/api/agent/v1` and `/api/v1` routes, including `/api/v1/library/*`, `/api/v1/push/devices` and `/api/v1/notifications/preferences`. | No macOS-specific route or client identity. Device or runner identity for desktops is a PX03 and delivery dependency. |
| `agentos/apns.py` with `agentos/push.py` | APNs sender using the device's `bundle_id` as `apns-topic`, with sandbox and production environments. The device registry stores `platform`. | Proven for the iOS bundle only. A macOS bundle needs its own push-capable signing (D2). Inert without configured provider credentials. |
| `agentos/library_*.py` (for example `library_product.py`, `library_materials.py`, `library_links.py`) | Library Knowledge, materials and links projections that the companion reads and searches. | Server projections only. Realistic-scale findability belongs to PX05. No native Library client exists. |
| `agentos/attention.py` | Decision-to-channel policy: hold-down, re-check before push, digests, Receipts before provider I/O. | The only native channel is APNs. Behavior for handled-elsewhere notifications on a second device needs C05 and E18. |
| C03 — Apply the approved visual design and accessible interaction patterns | Semantic tokens, component states and accessibility patterns for the companion to map. | No macOS platform mapping is defined, and the visual authority still needs reconciliation. |
| C05 — Give users clear notification preferences and dependable deep links | Notification preferences, attention lifecycle and exact-object deep links. | Scoped to existing channels and iOS. Mac notification categories and actions are not covered. |
| E18 — Mobile return-to-work and team handoff | Return summaries and cross-device handoff semantics for the Mac to join. | Mobile-first. The Mac as a handoff source or target is not specified there. |
| E22 — Install and first verified result | Server and CLI install, setup health checks and the first-result tutorial the Mac setup can point to. | Covers the Agent OS host, not a signed Mac app installer, updater or uninstaller. |

C03, C05, E18 and E22 are graph Ideas recorded in the [backlog receipt](2026-09-30-agent-os-product-experience-assets/backlog-review-receipt.json). Read their current state from Agent OS. This document does not assume any of them is complete.

## Core journey and handoff

The companion supervises work. It does not edit code. The journey covers AC1:

1. **Connect.** First run asks for the server URL and the agent token. The token goes into the Keychain. A connection check runs before any data is shown. The toolbar always shows connection state: connected, reconnecting, offline, or access denied.
2. **Navigate.** Each project window has a sidebar with Work, Builds, Needs you and Library. The main list keeps its selection and scroll position across refreshes. More than one project window can be open, each bound to one repository.
3. **Describe Work.** The Work composer accepts text plus dropped files, folders or a repository path. Local context is sent as references or uploads through the existing product API. The client never runs commands on the user's behalf.
4. **Review and decide.** The Build detail shows the result first, then proof: checks, diff summary and evidence links. Decision cards show the consequence before the action and use the same server authority as web and iOS.
5. **Hand off.** "Open in" actions reveal a local checkout in Finder or open it in the user's default editor or terminal. These actions are read-only. `agentos://` links and notification taps open the exact object and return position. Work opened on iPhone (E18) or web appears at the same object on the Mac.
6. **Reuse Library.** Search and inspect Library knowledge and attach it to Work, using the `agentos/library_*.py` projections.

## Native behavior and accessibility

This section covers AC2. It is proven only by XCUITest and accessibility audits on the supported Mac. Screenshots are not proof.

- AppKit-native menus include File › New Work, Window, Edit undo and redo, and Find, with standard shortcuts (⌘N, ⌘F, ⌘W, ⌘,) plus documented app shortcuts for Needs you and Approve or Ask for changes. No single-key action approves anything.
- Multiple windows, tabs and state restoration after relaunch.
- VoiceOver labels and rotor-friendly structure. Full Keyboard Access reaches every control. The text size setting, Increase Contrast, Reduce Motion and Reduce Transparency are respected.
- Decisions are not conveyed by color alone. Status announcements do not repeatedly interrupt VoiceOver.
- Uses the shared C03 semantic tokens through a macOS mapping, not the iOS layout scaled up. The design-authority amendment (D1) governs release.
- No web-view wrapper of `/work` counts toward this check.

## Offline, stale actions and denied access

This section covers AC3:

- **Offline.** Show the last snapshot with its observed time and a "stale" label. Disable consequential actions. Never show an unavailable value as zero or success.
- **Reconnect.** Recover missed state from the server snapshot or cursor, not from an assumed uninterrupted stream.
- **Stale actions.** Every action is revalidated by the server at execution time. A revision or authority conflict response refreshes the object and explains what changed. It is never retried automatically. A notification is a pointer to current server state, not authority to act.
- **Handled elsewhere.** A Decision answered on another device or on web disappears from Needs you after refresh and shows who handled it, using C05 and E18 semantics.
- **Denied access.** A 401 or 403 response, a revoked token or a removed workspace role stops all actions, deletes the stored token after confirmation, and shows a reconnect path. No cached content beyond the allowed scope stays visible.

## Install, update, uninstall and evidence

This section covers AC4. It depends on D2 for any signed or distributed build.

- **Install.** A drag-to-Applications or package install of the build type the owner authorizes. The first run reaches the connection check. Until D2 is approved, only local development builds are produced. Those builds are not distributed.
- **Update.** An in-place update preserves the Keychain token, settings and window state. A failed update leaves the previous version runnable (recovery). The update channel follows D2.
- **Uninstall.** A documented uninstall removes the app, `~/Library/Application Support` and `~/Library/Caches` data, preferences and the Keychain item. It deregisters the push device through `/api/v1/push/devices` when connected.
- **Evidence.** Each qualified build records the macOS version, Xcode version, git commit, signing identity class (none, development or Developer ID), XCUITest results and accessibility audit output. Stage 6 defines where this evidence lives in its own mission scope.

## Responsiveness qualification

This section covers AC5. These budgets are proposals that Stage 6 confirms on the supported hardware:

| Measure | Budget (p75 on the qualification Mac) |
| --- | --- |
| Cold launch to interactive window | ≤ 1.5 s (`XCTApplicationLaunchMetric`) |
| Input acknowledgment (keypress or click to visible response) | ≤ 100 ms |
| Window or detail open from list selection | ≤ 300 ms with cached data |
| List scrolling at 1,000 Work items | No hitch above 2 frames in the signpost interval |

**Agent completion time is measured separately from client responsiveness.** Client budgets cover only what the Mac app controls, measured from os_signpost intervals in XCTest. Planning and execution durations come from server mission timestamps and are reported in a separate column. They never count toward, or excuse, a client budget miss. A slow agent with an immediate, accurate "working" acknowledgment passes. A fast agent behind a frozen window fails.

## Staged missions

**Supported versions for every stage:** macOS 26 (Tahoe), deployment target `MACOSX_DEPLOYMENT_TARGET = 26.0`, on Apple silicon. Xcode 26 with the macOS 26 SDK, in Swift 6.0 language mode to match `apps/ios/project.yml`. The repository records no macOS or Xcode version. Stage 1 must record `sw_vers` and `xcodebuild -version` from the qualification Mac and fail if either is below these versions. Changing the floor is owner decision D3.

Each stage is one mission. Xcode exists only on the owner's Mac (see `apps/ios/README.md`). Each stage therefore has a socket-free Python check that runs anywhere, plus a Mac-only Xcode check, following the `tools/verify_ios_contract.py` pattern. Stages do not edit `apps/ios` except through the explicitly listed shared-source references. They incur no signing or distribution spend.

1. **Project, shared sources and contract proof** — covers the toolchain basis and contract part of AC1.
   - Files this stage may change: `apps/macos/project.yml`, `apps/macos/README.md`, `apps/macos/AgentOSMac/App/AgentOSMacApp.swift`, `tools/verify_macos_contract.py`, `tests/test_macos_contract.py`.
   - Work: an XcodeGen project whose `AgentOSMacContractTests` target compiles the existing `apps/ios/AgentOS/Models/*.swift` and `apps/ios/AgentOS/API/APIClient.swift` and `MutationKeys.swift` by path, against the existing fixtures, without copying them.
   - How this stage is proven: `python3 -m unittest tests.test_macos_contract -v` (socket-free changed-surface and project checks); on the Mac, `python3 tools/verify_macos_contract.py` (`xcodegen` plus `xcodebuild test -destination 'platform=macOS'`).
   - What the stage depends on: PX03 shared contracts accepted. Owner decision D1 is recorded, or the stage stays local-only.
   - Supported macOS and Xcode: macOS 26.0; Xcode 26.
2. **Core journey windows** — covers AC1.
   - Files this stage may change: `apps/macos/AgentOSMac/App/`, `apps/macos/AgentOSMac/Screens/`, `apps/macos/AgentOSMac/Store/`, `apps/macos/AgentOSMacUITests/JourneyUITests.swift`, `apps/macos/project.yml`.
   - Work: connect, sidebar navigation, Work composer with local file and folder references, Build review, decisions, Library search, read-only "Open in" handoff, and `agentos://` routing.
   - How this stage is proven: `python3 -m unittest tests.test_macos_contract -v`; on the Mac, `xcodebuild test -scheme AgentOSMac -destination 'platform=macOS' -only-testing:AgentOSMacUITests/JourneyUITests` against a disposable `AGENTOS_STATE_ROOT` server.
   - What the stage depends on: Stage 1, plus C05 deep-link vocabulary and E18 handoff semantics as available.
   - Supported macOS and Xcode: macOS 26.0; Xcode 26.
3. **Native behavior and accessibility** — covers AC2.
   - Files this stage may change: `apps/macos/AgentOSMac/App/Commands.swift`, `apps/macos/AgentOSMac/Theme/`, `apps/macos/AgentOSMac/Screens/`, `apps/macos/AgentOSMacUITests/AccessibilityUITests.swift`, `tools/gen_macos_tokens.py`, `tests/test_macos_theme.py`.
   - Work: menus and shortcuts, multiple windows, state restoration, a VoiceOver and Full Keyboard Access pass, contrast and motion settings, and the C03 token mapping.
   - How this stage is proven: `python3 -m unittest tests.test_macos_theme -v`; on the Mac, `xcodebuild test -scheme AgentOSMac -destination 'platform=macOS' -only-testing:AgentOSMacUITests/AccessibilityUITests`, including `performAccessibilityAudit()`.
   - What the stage depends on: Stage 2; C03 tokens and a reconciled visual authority.
   - Supported macOS and Xcode: macOS 26.0; Xcode 26.
4. **Offline, stale actions, denied access and connection status** — covers AC3.
   - Files this stage may change: `apps/macos/AgentOSMac/Store/`, `apps/macos/AgentOSMac/Screens/ConnectionStatusView.swift`, `apps/macos/AgentOSMacUITests/ResilienceUITests.swift`, `apps/macos/AgentOSMacContractTests/ConflictDecodeTests.swift`, `apps/macos/project.yml`.
   - Work: stale snapshot labelling, reconnect recovery, conflict refresh, handled-elsewhere display, and token removal on denial.
   - How this stage is proven: `python3 -m unittest tests.test_macos_contract -v`; on the Mac, `xcodebuild test -scheme AgentOSMac -destination 'platform=macOS' -only-testing:AgentOSMacUITests/ResilienceUITests -only-testing:AgentOSMacContractTests`.
   - What the stage depends on: Stage 2.
   - Supported macOS and Xcode: macOS 26.0; Xcode 26.
5. **System notifications** — covers the notification part of AC1 and AC3.
   - Files this stage may change: `apps/macos/AgentOSMac/Push/PushRegistration.swift`, `apps/macos/AgentOSMac/AgentOSMac.entitlements`, `apps/macos/project.yml`, `agentos/push.py`, `tests/test_apns.py`.
   - Work: an AppKit `UNUserNotificationCenter` registration using the macOS bundle ID, a tap that opens the exact object, re-checking server state before acting, and server registry acceptance of the macOS `platform` value if needed. With D2 unapproved, only a disabled-by-default scaffold and local notifications are proven.
   - How this stage is proven: `python3 -m unittest tests.test_apns -v`; on the Mac, `xcodebuild test -scheme AgentOSMac -destination 'platform=macOS' -only-testing:AgentOSMacUITests/NotificationRoutingUITests`.
   - What the stage depends on: Stage 4 and C05. Live APNs delivery additionally needs D2.
   - Supported macOS and Xcode: macOS 26.0; Xcode 26.
6. **Install, update, uninstall, evidence and responsiveness qualification** — covers AC4 and AC5.
   - Files this stage may change: `apps/macos/README.md`, `apps/macos/AgentOSMacUITests/PerformanceTests.swift`, `tools/qualify_macos.py`, `tests/test_qualify_macos.py`.
   - Work: install, update, recovery and uninstall drills for the authorized build type; the evidence record; signpost and launch metrics against the budgets above. Agent completion time is reported in a separate column from server mission timestamps and never mixed into client budgets.
   - How this stage is proven: `python3 -m unittest tests.test_qualify_macos -v`; on the Mac, `python3 tools/qualify_macos.py --evidence <AGENTOS_STATE_ROOT>/macos-qualification`.
   - What the stage depends on: Stages 3–5. Any signed, notarized or distributed build requires D2. Without D2 the stage qualifies a local development build only and says so.
   - Supported macOS and Xcode: macOS 26.0; Xcode 26.

Coverage: AC1 is covered by Stages 1, 2 and 5; AC2 by Stage 3; AC3 by Stages 4 and 5; AC4 and AC5 by Stage 6. Each mission still needs its own approval, base commit and list of files it may change. A stage that cannot fit its listed files is split before implementation.

## Owner decisions

These decisions are separate from one another. None is approved by this document:

- **D1 — Amend the native-Mac deferral.** Change `docs/design/DESIGN_SYSTEM.md` and `docs/design/work-canvas-builds/README.md` to admit a native macOS companion, with a Mac platform mapping. This is a design-authority decision. It is not implied by PX06 being queued.
- **D2 — Signing and distribution spend (separate, unapproved).** Choose whether to pay for Apple Developer Program membership for Mac distribution, Developer ID signing and notarization, Mac App Store submission or direct download, and any update hosting. Separate authorization of that spend is required. Its status is **unapproved**. Until it is approved, no stage purchases membership, creates certificates or profiles, notarizes, publishes or sets up an update feed. This document does not observe whether any existing membership already covers macOS.
- **D3 — Supported version floor.** Accept macOS 26 and Xcode 26 as the only supported versions, or also support macOS 15 at extra qualification cost.
- **D4 — App identity.** The Mac app's name, icon and bundle identifier (proposed `com.btm.agentos.mac`). This follows PX01 brand decisions.
- **D5 — Pilot surface matrix.** Confirm that pilot cohorts list the Mac as unsupported until Stage 6 qualifies it.

## Out of scope

- A general-purpose IDE, code editor, terminal emulator or local agent runner in the companion.
- A web-view wrapper presented as native, and any claim of parity with web.
- Windows (PX07), Linux desktop (PX08) and Android (PX09).
- New server authority, approval semantics or notification policy beyond what Stages 4–5 list.
- Pricing, spend approval, Apple program enrollment, certificates, notarization, App Store submission and public distribution. Each needs D2.
- Changes to `apps/ios` behavior. The companion reuses those sources by reference only.
- Screenshots or proof captures as acceptance evidence on their own.
