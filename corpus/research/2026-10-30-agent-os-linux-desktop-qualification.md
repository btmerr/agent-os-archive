---
title: Agent OS Linux desktop qualification specification (PX08)
source: PR 1311 synthesis carried forward onto d1f49ddd81f8f255f9ca4bf09415e455351d56fb with repository references linked inline
fetched: 2026-10-30
reverify: 30
topics: linux-desktop, native-client, qualification, accessibility, packaging, px08, planning
kind: research
corpus_status: current
applies: planning
---

# Linux desktop qualification for Agent OS

## Purpose

PX08 stage 1 grants planning authority only. It adds no client code, packaging manifest, desktop entry, CI job or publication. It selects one bounded Linux desktop target, defines how that target is qualified, names the environments that stay unqualified, and stages the native client work as later missions with separate approval.

The origin is the PX08 row in `corpus/reviews/2026-09-30-agent-os-product-experience-review.md` (“Qualify and deliver native Linux desktop support for the core workflow”, dependent on PX03). The product rule comes from `corpus/research/2026-09-30-agent-os-product-experience-specification.md`: Windows/Linux desktop is a later explicit platform candidate, and browser access or terminal support is not native parity. The roadmap row “Broader platform support” in `corpus/research/2026-09-30-agent-os-product-experience-delivery.md` requires a published supported/unsupported matrix and forbids inferring native support from web availability. This document supplies that matrix for Linux.

No external page was fetched for this synthesis and nothing was captured into the Library. Every platform fact below is **unverified until recapture**. This covers toolkit versions, portal interface names, distribution release lifetimes, Flatpak runtime branches, AT-SPI behavior and notification server capabilities. The owner must recapture the relevant upstream pages through `agentos/library_capture.py` before the first implementation mission is approved. The fetched date records this synthesis, not an upstream capture.

## Target selection

Each candidate is assessed against seven criteria: native conventions (header bars, keyboard shortcuts, system dialogs, light/dark and text scaling), AT-SPI accessibility, XDG notifications, URL-handler deep links, offline cache, maintenance capacity, and reuse of the PX03 shared contracts.

| Candidate | Native conventions | AT-SPI accessibility | XDG notifications and deep links | Offline cache | Maintenance capacity | PX03 contract reuse | Outcome |
|---|---|---|---|---|---|---|---|
| A. GTK4 + libadwaita, packaged as Flatpak | GNOME HIG conventions by default; adaptive layouts | Built-in AT-SPI bridge through the toolkit accessibility layer | Notification portal and `x-scheme-handler` registration through the desktop entry | Local store under the sandboxed XDG data directory | One toolkit, one runtime, one session target | Decodes the same JSON response the iOS client decodes | **Selected** |
| B. Qt 6 (Qt Quick or Widgets), packaged as AppImage | Good on KDE Plasma; visibly foreign on GNOME without extra theming | AT-SPI through the Qt accessibility bridge; coverage of custom Quick controls must be hand-built | Desktop notifications available; scheme registration depends on per-distribution integration that AppImage does not install | Local store possible | AppImage has no update channel or sandbox by default; licence review adds owner work | Same JSON reuse is possible | Rejected for the first tier |
| C. Tauri or Electron webview shell of the browser UI | Browser chrome conventions inside a window, not desktop conventions | Inherits web accessibility, not native AT-SPI roles for the shell | Notifications and scheme registration available through the shell | Browser storage, tied to the web UI's caching model | Adds a second web runtime to keep patched | Reuses the browser UI, not the PX03 client contract | Rejected; not native parity |
| D. Terminal client (existing TUI/CLI) | Terminal conventions only | Depends on the terminal emulator | No desktop notification or deep-link ownership | Not designed for offline review | Already maintained | Shares the API | Not a candidate for native parity; remains supported as terminal access |

**Selection: Candidate A, a GTK4 + libadwaita client distributed as a Flatpak.** It satisfies native conventions, accessibility, notifications and deep links through one toolkit and one portal-based sandbox, and it bounds maintenance to a single runtime.

Rejection reasons:

- **Qt 6 / AppImage** is rejected for the first tier, not permanently. On the selected GNOME session it needs extra theming to look native. AppImage gives no sandbox, no portal-mediated permissions and no update channel, so install/update/uninstall qualification would need a separate updater. A KDE Plasma tier could later reopen Qt with its own qualification.
- **Tauri or Electron webview shells** are rejected because they wrap the browser UI. A webview shell of the browser UI is **explicitly not native parity**: it inherits browser navigation, browser accessibility and browser storage, and it would let web availability stand in for native support, which the delivery roadmap forbids. Browser access remains supported as browser access.
- **Terminal access** stays useful and supported, but it is not counted as a desktop client.

## Support matrix

Exactly one tier is qualified. The qualified triple is:

| Tier | Distribution | Desktop session | Packaging format | Architecture |
|---|---|---|---|---|
| Qualified | Ubuntu 24.04 LTS | GNOME on Wayland | Flatpak | x86_64 |

Qualified means every protocol row below has passed on this triple at the device/owner stage. Until that happens the tier is the *target* tier, and no release note may call Linux support qualified.

Every other environment is unqualified. They are named in Unqualified environments below. An unqualified environment may run the client but receives no support claim, no release gate and no regression promise.

## Qualification protocol

Each behavior is checked at the model layer where possible and on the desktop where needed. **Sandbox** proofs run socket-free in the agent sandbox: they decode the PX03 JSON contracts, meaning the mission and decision collection responses that `tools/verify_ios_contract.py` regenerates into `apps/ios/AgentOSContractTests/Fixtures` (for example `apps/ios/AgentOSContractTests/Fixtures/missions_valid.json` and `apps/ios/AgentOSContractTests/Fixtures/decisions_shape_broken.json`). They use headless model and view-model tests with no display server and no loopback socket. **Device/owner** proofs need a real Ubuntu 24.04 GNOME Wayland desktop with the Flatpak installed, run by the owner or a device runner, and are recorded with the build identifier.

| Behavior | What must be true | Sandbox proof | Device/owner proof |
|---|---|---|---|
| Keyboard | Every action reachable without a pointer; visible focus; standard shortcuts; shortcut help | Action table maps every command to an accelerator; no command lacks one | Keyboard-only walkthrough of Work, Builds, Needs you and Library |
| Window | Window size, position and split restore; multiple project windows; adaptive layout at narrow width | Window-state serialization round-trips | Resize, maximize, tile and restore on Wayland |
| Accessibility | AT-SPI roles, names and states on every control; status announcements without repeated interruption; text scaling; high contrast | Every view model exposes an accessible label and role | Orca walkthrough and Accerciser inspection; large-text and high-contrast settings |
| Navigation | Back/forward history; return position, selected filters and unsaved input preserved | Navigation stack restores from serialized state | Navigate away and back during a running Build |
| Review | Result, evidence and decision reachable; summary first; stale actions refused | Decision fixtures decode; a shape-broken fixture fails visibly instead of rendering empty | Approve and decline a real decision against the core |
| Notification | XDG notification is a pointer to current server state, not authority; activation opens the exact object | Notification payload maps to a deep-link target; stale payloads re-fetch | Notification arrives, activates, and does not act on stale state |
| Deep link | The registered URL scheme opens the exact Work, Build or decision and return position | URL parser round-trip over every object kind in the fixtures | `xdg-open` on a link from outside the app |
| Identity | The client authenticates as the signed-in owner; secrets stay in the Secret Service keyring, never in files or logs | Credential storage interface is mocked; no token appears in serialized state | Sign in, sign out, and keyring inspection |
| Offline | Last-known Work and Library state readable offline, clearly marked stale; no write is queued silently | Cache serves fixtures with the network stubbed off | Disable networking and browse |
| Disconnection | Losing the core mid-session shows connection status and reconnects without losing input | Simulated transport failure on the stubbed client | Stop the core during an open review |
| Continuity | Work started on another client (web, iOS, terminal) continues here at the same object | Shared IDs from the fixtures resolve to the same views | Open on Linux a Build started on iOS |
| Search | Library and Work search with stable results and keyboard selection | Search over a large-history fixture with duplicate titles | Search against a real Library |
| Install | Flatpak install registers the desktop entry, icon and URL handler | Not provable in the sandbox | Clean install on a fresh Ubuntu 24.04 user |
| Update | Update preserves cache, settings and sign-in; a failed update leaves the prior version usable | Settings and cache schema migrations tested | Update across two builds |
| Uninstall | Uninstall removes the app; documented data removal leaves no credential behind | Not provable in the sandbox | Uninstall and inspect the keyring and data directories |
| Responsiveness | Input acknowledged promptly; list scrolling and view switches stay smooth on large histories | Model-layer timing over large fixtures as a regression guard only | Measured on the qualified device with recorded frame and input timings |

Client responsiveness is measured separately from agent completion time. Responsiveness covers input acknowledgment, view switches, list rendering and scrolling inside the client. It never includes how long a Build or model call takes to finish. A slow agent with a prompt acknowledgment passes; a fast agent behind a frozen window fails. Thresholds are proposed by the first implementation mission and approved by the owner; the web targets in the product experience specification are a reference, not a Linux threshold.

## Reuse and shared contracts

The client consumes the same server responses as the iOS client and the web UI. It defines no Linux-only API. The mission collection response parity check in `tests/test_ios_contract.py`, backed by `tools/verify_ios_contract.py`, is the pattern the Linux decode tests follow: the fixtures are regenerated from the live server shape, so a server response change breaks every client test in the same commit. The client reads the fixture directory directly rather than copying it.

API behavior, authentication and pagination follow `docs/AGENT_API.md`. Product vocabulary (Work, Builds, Needs you, Library) follows the product experience specification. If PX03 publishes a client-neutral fixture location, the Linux tests move to it in the same mission that moves the iOS tests. Identity follows the owner setup in `docs/identity-owner-setup.md`; the Linux client adds no identity authority.

## Staged missions

Each later mission needs separate approval. The proposed client files do not exist yet. The steps below separate changes that can be checked without a desktop from those that need the installed app. Installed-app checks for L2–L5 wait for L6; L7 brings their records together before any support claim.

1. **L1 — Contract decode core.** Depends on PX03 response formats and this document. Adds a headless client library under `apps/linux/` that decodes the shared fixtures. How the result is checked: sandbox decode tests over valid and shape-broken fixtures; no UI.
2. **L2 — Views, navigation and keyboard.** Depends on L1. Adds the GTK4/libadwaita views for Work, Builds, Needs you, Library and review. How the result is checked: sandbox view-model, navigation, search and keyboard action-table tests; device keyboard walkthrough.
3. **L3 — Accessibility.** Depends on L2. How the result is checked: sandbox label/role coverage; device Orca and Accerciser pass recorded by the owner.
4. **L4 — Notifications, deep links, identity.** Depends on L2. Adds the URL handler, notification mapping and Secret Service storage. How the result is checked: sandbox URL and payload round-trips; device notification activation, `xdg-open` and sign-in/sign-out.
5. **L5 — Offline cache, disconnection and continuity.** Depends on L1 and L2. How the result is checked: sandbox stubbed-transport tests; device network-off and core-stop runs.
6. **L6 — Flatpak packaging: install, update, uninstall.** Depends on L2 and the owner's publication and signing decisions. Adds the Flatpak manifest and desktop entry. How the result is checked: device-only clean install, update across two builds, uninstall inspection.
7. **L7 — Responsiveness and tier qualification.** Depends on L1–L6. How the result is checked: device timing record on the qualified triple and a full protocol pass; the owner then decides whether to publish the tier as qualified.

## Owner decisions reserved

This document does not make the following decisions:

- **Target approval.** Approving Ubuntu 24.04 LTS + GNOME on Wayland + Flatpak as the qualified tier, or replacing it.
- **Publication channel.** Whether the Flatpak is published on Flathub, a self-hosted Flatpak remote, or not published. No publication happens under this document.
- **Signing.** Repository and bundle signing keys, their custody and rotation.
- **Maintenance commitment.** Whether Agent OS commits to maintaining a Linux client, for how long, and what platform demand evidence justifies it, as the delivery roadmap requires.
- Thresholds for responsiveness, and any later second tier (for example KDE Plasma).

No pricing, renaming or control change is made here.

## Unqualified environments

The following environments are named as unqualified. They carry no support claim:

- Ubuntu 24.04 LTS with GNOME on X11.
- Ubuntu releases other than 24.04 LTS, including interim releases.
- Fedora Workstation (GNOME) and Fedora KDE.
- Debian stable.
- Arch Linux and Manjaro.
- Linux Mint (Cinnamon).
- Pop!_OS (COSMIC).
- KDE Plasma on any distribution.
- Xfce, MATE, LXQt and tiling window managers such as Sway and i3.
- AppImage, Snap, .deb and .rpm packaging of the client.
- ChromeOS Linux containers, WSL and remote desktop sessions.
- ARM64 (aarch64) on any distribution.
- The browser UI on Linux, and any webview shell of it, which remain browser access rather than native parity.
