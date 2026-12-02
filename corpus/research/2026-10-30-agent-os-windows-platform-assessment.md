---
title: Agent OS Windows platform assessment (PX07) — Windows installer update model
source: repository synthesis at 57ac82f191d5623689a2d28dc46a822722e0938e; Microsoft references listed below
fetched: 2026-10-30
reverify: 30
topics: windows, px07, installer, update, msix, desktop
kind: research
corpus_status: current
applies: planning
---

# PX07 Windows platform and packaging assessment

## Summary

Recommend qualifying a Windows 11 x64 desktop companion connected to a customer-operated Agent OS server. Use a per-user MSIX package and an explicitly chosen update feed. This is a proposed support target, not a claim that a Windows client exists or has passed device testing. Browser access does not establish native Windows support.

The Windows installer update model is the subject of this assessment. Windows should present the same Work, Build, Library and decision identities as iOS, while using Windows keyboard, window, accessibility and file conventions. Keep execution on the existing server and workers. Brian must decide the build host, distribution, signing and update arrangements before Windows client implementation begins.

The platform expansion direction comes from `corpus/research/2026-09-30-agent-os-product-experience-specification.md` (broader platforms) and `corpus/research/2026-09-30-agent-os-product-experience-delivery.md` (broader platform support). Neither document establishes a Windows implementation or a packaging toolchain.

## Supported Windows versions

Choose Windows 11 Pro and Enterprise, version 25H2, x64, on currently serviced cumulative updates, as the initial qualification target. Test both editions; publish the exact OS build numbers with results. Require a standard user account, 8 GB RAM, an SSD and a 1280×720 display. The proposed client must not require administrator rights, WSL, Docker, Python or a local agent engine.

Exclude Windows 10, Windows Server, Windows in S mode, ARM64 and untested Windows 11 releases from the initial native support claim. Windows 10 extended servicing is not a reason to take on another desktop target. Add another Windows release or architecture only after repeating the device and package exercises below. Home edition is also outside this first matrix rather than implicitly certified.

Evidence: Microsoft's Windows release health and Windows 11 Home/Pro and Enterprise lifecycle pages [M1–M3] distinguish release and edition servicing; MSIX supports per-user app deployment [M4]. These are proposed product bounds, not OS minimum requirements inferred from an existing binary. Lifecycle URLs are reference leads; they were not fetched in this run. Confirm the current servicing dates and selected SDK support on the chosen build host before coding. The repository's broader-platform direction cited above supplies the reason to keep the matrix narrow.

## Execution and connection arrangement

Choose a remote companion: the Windows process renders server projections and keeps only connection settings, bounded cached reads, unsent drafts and pending request identities locally. The self-hosted server retains the graph, history, authorization, provider credentials and job ownership. Existing workers execute agents; Windows sleep, logout or app closure must not cancel or falsely complete those jobs. Do not bundle a Windows server or worker.

Connect to an operator-configured HTTPS origin over a reachable private network or the operator's existing HTTPS ingress. Validate the certificate using Windows trust; do not offer a certificate-validation bypass. Show the server and repository identity in each project window. A second server is a separate connection, credential and cache namespace. Disconnecting removes local access, not server history. Never translate a server repository root into an assumed Windows checkout path.

Use the bearer-authenticated native HTTP routes described in `docs/AGENT_API.md`, including bounded Work/Build pages and event continuation. Persist the request identity across an ambiguous lost response. Credentials belong in Windows protected credential storage, not ordinary settings, logs or an MSIX package. MCP is optional for external tools: `docs/MCP.md` and `agentos/mcp.py` describe a stateless stdio-to-HTTP transport, not a desktop session, event subscription or independent authority source. No MCP dependency is needed for the companion itself.

Identity is a current limitation: `docs/identity-owner-setup.md` explicitly separates staged browser passkeys from native callbacks and workspace entry. Do not claim that a Windows Hello ceremony already yields application access. Initial qualification uses an explicitly provisioned, appropriately scoped existing API credential; a later identity bridge needs its own design and authorization before replacing that path.

## Installer and update model

Choose one per-user MSIX package identity, installed through App Installer for a private pilot, subject to Brian's distribution and signing decisions. MSIX provides package identity, signature validation and managed replacement [M4–M6]. No installer is created by this assessment. Do not install a service, open a firewall port or alter the self-hosted server. Defer the UI framework choice until the build host can demonstrate packaging, UI Automation and system integration with the chosen SDK.

Recommend a private, HTTPS App Installer feed [M5] with manual acceptance of a published update during qualification. Keep stable and pilot feeds distinct; record the selected feed and installed version. Save drafts before replacement, refuse a package with the wrong publisher or signature, and recover after interruption by launching a complete installed version. Do not promise automatic downgrades: retain the previous signed artifact, prove side-effect-free cache recovery, and document an explicit reinstall procedure if a package cannot be rolled back.

MSIX app data may be removed during uninstall [M4]. Therefore keep credentials in protected OS storage and durable unsent drafts in a documented per-user data location outside package-managed app data; verify their actual lifecycle rather than assuming survival. Normal uninstall removes binaries, shortcuts and protocol registration, revokes/removes this device's local credential, and preserves drafts and connection metadata without secrets for an explicit reinstall or export. A separate, informed local-data removal choice can erase retained local data. Neither action deletes remote Work, Builds, history or provider credentials, or revokes other devices.

Evidence: `docs/INSTALL.md` treats server updates and archival removal separately, while `docs/AGENT_API.md` defines append-only Work revisions and replay-safe writes. Windows packaging must preserve those data boundaries. Microsoft's package-signing documentation [M6] requires matching publisher identity and a trusted signing chain; neither a self-signed pilot nor public distribution is approved here.

## Shared contract conformance

### Keyboard and window conventions

Use Tab/Shift+Tab focus traversal, visible focus, Enter/Space activation, Escape dismissal, Ctrl+F search, Ctrl+N new Work and Alt+F4 window closure. Preserve unsent drafts when a window closes. Project windows retain their own server/repository and selection; opening a decision should activate the matching window. Arrow-key canvas movement must preserve the same saved coordinates as pointer movement.

Governing evidence: `apps/ios/AgentOSUITests/CanvasInteractionUITests.swift` tests drag/arrow persistence and split workspace behavior; `apps/ios/AgentOSUITests/RemainingNativeInteractionsUITests.swift` tests navigation context and older-page appends. Payload parity comes from `apps/ios/AgentOSContractTests/ContractDecodeTests.swift`; revision saves and paging are defined in `docs/AGENT_API.md`, with tool counterparts in `docs/MCP.md`. iOS tests do not prove Windows shortcuts, multiple windows or focus restoration; those need Windows device observations.

### Accessibility

Choose Windows UI Automation semantics with Narrator names, roles, state and focus announcements. Test keyboard-only approval, high contrast, reduced motion, 200% text and display scaling, long titles and dialog focus return. Do not communicate denied, disconnected or completed states through color alone.

Governing evidence: `apps/ios/AgentOSUITests/BuildDecisionUITests.swift` keeps decision choices reachable at accessibility sizes; `apps/ios/AgentOSUITests/BuildRecoveryUITests.swift` and `apps/ios/AgentOSUITests/RemainingNativeInteractionsUITests.swift` cover reflow and project focus. Shared status/action data is governed by `docs/AGENT_API.md` and decoded in `apps/ios/AgentOSContractTests/ContractDecodeTests.swift`. Narrator and Windows scaling remain untested; no iOS screenshot establishes their behavior.

### Files and deep links

Use Windows file pickers for explicit local selection and export; show local filenames separately from server artifact references. Never silently upload a directory or interpret a server path as local authority. Register the existing Agent OS decision/mission URI scheme only through the package, validate the identifier, and resolve the destination through the selected authenticated server. An unknown server requires connection selection, not credential forwarding. A link opens a review surface and never approves an action.

Governing evidence: `apps/ios/AgentOSUITests/DecisionDeepLinkUITests.swift` covers cold launch, warm arrival, preserved foreground navigation and an unavailable old decision. `apps/ios/AgentOSUITests/RemainingNativeInteractionsUITests.swift` covers canonical Library source links. `docs/AGENT_API.md` defines consumer deep-link targets and Library artifact routes; `apps/ios/AgentOSContractTests/ContractDecodeTests.swift` decodes Library and notification targets. Windows file pickers and URI registration are additional platform work, not existing iOS file-import proof.

### Identity

Keep application identity, project authority and model-provider access distinct. Display authentication failure without destroying drafts. Browser passkeys use the configured HTTPS relying-party origin; Windows Hello may serve as an authenticator only when supported by that ceremony. No embedded-browser passkey shortcut, native token exchange or paid identity provider is assumed.

Governing evidence: `docs/identity-owner-setup.md` states that staged passkeys do not grant workspace access and that native callbacks remain separate work. `agentos/governance_http.py` and `agentos/governance_http_transport.py` constrain auth routes, origin and cookies; `docs/AGENT_API.md` governs bearer authority and `docs/MCP.md` preserves it over tools. `apps/ios/AgentOSUITests/WorkCreationUITests.swift` tests authentication-failure draft preservation, while `apps/ios/AgentOSContractTests/ContractDecodeTests.swift` tests typed HTTP errors. There is no native passkey end-to-end contract test in these iOS tests; qualify that bridge separately before advertising it.

### Notifications

Render the server's action, reason, consequence, recommendation, affected goal and attention tier unchanged in meaning. Start with in-app attention and optional local Windows toasts while the app is connected. Do not claim background Windows push delivery from the existing APNs registration route. Notification activation uses the same authenticated deep-link resolver; denied OS permission leaves in-app attention available.

Governing evidence: `apps/ios/AgentOSContractTests/ContractDecodeTests.swift` tests valid and malformed notification payloads; `apps/ios/AgentOSUITests/DecisionDeepLinkUITests.swift` tests arrival and obsolete targets; `apps/ios/AgentOSUITests/RemainingNativeInteractionsUITests.swift` tests Work attention routing. `docs/AGENT_API.md` defines semantic tiers and the native push-device exception; `docs/MCP.md` explicitly supplies no progress-notification service. Windows background delivery would require a separately chosen transport.

### Offline and reconnect

Show disconnected with the last observation time; cached content is never live status. Preserve unsent drafts, selection and pending request identities. Disable authority-changing actions while disconnected. On reconnect fetch fresh detail and permissions, resume bounded event pages from the saved continuation, and reconcile before enabling actions. Do not replay an approval automatically. An ambiguous write retries only the same intent with the same idempotency key.

Governing evidence: `apps/ios/AgentOSUITests/BrainReachabilityUITests.swift` distinguishes an unreachable server from Brain off; `apps/ios/AgentOSUITests/WorkCreationUITests.swift` preserves offline drafts. `apps/ios/AgentOSContractTests/ContractDecodeTests.swift` tests lost-response key reuse, relaunch persistence and cursor advancement through unreadable event rows. `docs/AGENT_API.md` defines event continuation and pagination; `docs/MCP.md` documents caller-owned retry identities and event polling, with no transport cache or automatic retry.

### Stale and denied actions

Carry the base revision digest and current server-issued action context. A conflict preserves the draft, explains that the saved version changed, and offers reload/reconciliation. A denied action explains the refusal and offers no blind retry. Re-fetch eligibility after notification activation, resume or reconnect; local visibility never establishes authority.

Governing evidence: `apps/ios/AgentOSUITests/WorkNoteEditingUITests.swift` tests conflict and read-only draft preservation; `apps/ios/AgentOSUITests/WorkSuggestionUITests.swift` tests conflict without repetition and denial without retry. `apps/ios/AgentOSContractTests/ContractDecodeTests.swift` tests definitive rejection releasing a pending key and typed HTTP failures. `docs/AGENT_API.md` defines revision-conflict and permission responses; `docs/MCP.md` carries these refusals without overriding them. Windows must demonstrate both an old revision and revoked access against the server.

## Qualification plan

Choose a two-machine exercise: a clean Windows device or VM as the client and a separately running self-hosted server with disposable data. Run on Windows 11 Pro and Enterprise 25H2 x64, recording cumulative build, CPU, RAM, display scaling, client/package version, server commit and network conditions. Use an 8 GB, four-logical-core SSD machine as the lower target; use a physical Windows device for Narrator, credential storage and passkey observations. Evidence comes from the paging, revision and event contracts in `docs/AGENT_API.md`, replay tests in `apps/ios/AgentOSContractTests/ContractDecodeTests.swift`, and removal boundaries in `docs/INSTALL.md`; the following sizes and timing thresholds are proposed engineering targets, not measurements.

Use a normal dataset of 20 projects, 2,000 Work items, 5,000 Builds and 50,000 history events, plus a large dataset of 100 projects, 10,000 Work items, 25,000 Builds and 250,000 events across two years. Include long/localized titles, old decisions, attachments, failed Builds and denied project access. Search must find an item from the oldest quarter, not just the first loaded page. Honor server page limits and opaque cursors; no full-history fetch on launch.

| Exercise | Procedure and observations to retain |
| --- | --- |
| Clean install | Install as a standard user without development tools; verify publisher, package identity, shortcuts, selected connection and no service/firewall change. Connect, create Work, open a Build and follow a cold deep link. Record failed trust, insufficient disk space and canceled-install behavior. |
| Update | Install version N, save one draft and leave another write with a lost response; install N+1 through the pilot feed. Verify settings, retained drafts, credential access, pending intent and server IDs. Interrupt download and replacement; reject a tampered/wrong-publisher artifact. Exercise the documented previous-version reinstall without losing local drafts or changing server history. |
| State-safe uninstall | Snapshot remote IDs/history and a retained local draft; uninstall, verify binaries and URI registration disappear and the device credential is removed. Reinstall and explicitly reconnect: retained drafts can be recovered and remote history is unchanged. Test the separate local-data removal choice and verify it does not reach server state. |
| Responsive navigation and search | On each dataset, run 30 repetitions of project switch, Work/Build detail, back navigation, older-page load and title/ID search. Record cold startup separately from warm operations. Target p95 input acknowledgement within 100 ms, warm navigation within 300 ms, search first results within 1 s at 100 ms RTT, and a usable first window within 3 s of process start. Record wall time and main-thread stalls; a visible spinner alone is not a result. |
| Disconnection and reconciliation | Repeat navigation/search with 500 ms RTT, a 60-second outage, lost write response, server restart and Windows sleep/resume. Within 2 s of a detected connection failure show cached/disconnected state; uncached search reports unavailability rather than empty results. Confirm draft survival, cursor recovery without missed history, no duplicate write, and refusal of an old revision or revoked permission. |
| Windows interaction | Exercise all seven conformance areas above at 1280×720 and 1920×1080, 100%/200% scaling, Narrator, high contrast and keyboard-only use. Include two project windows, notification permission denial, warm/cold links and a resolved decision. Retain a recording plus timestamped logs without secrets. |

Measure agent completion time separately: record server acceptance, queue duration, agent start, agent finish and delivery timestamps for a fixed small task. Report these durations beside client input-to-paint and request-to-result timings; do not subtract agent time from a blocked UI or describe a fast spinner as fast agent execution. Run navigation/search both with no job and with a running job so client responsiveness remains visible under activity.

No Windows install, update, uninstall, browser passkey, accessibility or timing observation has been performed for this assessment. Later implementation must supply actual device results before any native support claim. A failed contract or lost draft blocks shipping; a timing miss requires profiling and a revised measurement before expanding the matrix.

## Investment decision

Brian must answer each row and name who maintains releases before any Windows client implementation starts. Cost classes are relative resource categories, not quotes or spending approval. Recommendations are conditional proposals.

| Prerequisite decision | Options | Evidence | Cost class | Recommendation / answer Brian must give |
| --- | --- | --- | --- | --- |
| Windows build host | Existing licensed Windows 11 x64 machine; isolated VM on existing capacity; metered hosted Windows runner; new physical machine | No Windows build pipeline is established by this assessment. MSIX SDK tooling [M4, M6] needs a demonstrated build path; physical accessibility and Hello tests cannot be inferred from a headless runner. | Existing capacity: low incremental; hosted: recurring; new device: capital plus maintenance | Prefer existing licensed capacity plus access to a physical test device. Name the host, license owner, isolation and artifact retention policy; request a purchase decision only if existing capacity fails. |
| Distribution channel | Private App Installer pilot; Microsoft Store; enterprise-managed MSIX deployment | App Installer supports an external package feed [M5]; Store publishing adds account and certification work [M7]. Customer-managed installations may prohibit sideloading. | Private: hosting/support; Store: account and submission operations; enterprise: customer deployment support | Prefer a private pilot for initial device exercises. Brian must choose recipients, permitted install policy and release operator before sharing a package; reconsider Store after demand is demonstrated. |
| Code signing | Organization-trusted pilot certificate; publicly trusted signing service/certificate; Store-managed signing | MSIX publisher identity and trust must match [M6]. A private trust root adds recipient administration; public signing needs identity checks, protected keys and revocation handling. | Private: administration; public: recurring service/certificate and identity operations; Store: account/compliance operations | Prove the package with an explicitly authorized internal trust arrangement first. Brian must name the publisher, key custodian and renewal/revocation owner; no certificate or service is selected here. |
| Update channel | Manual signed package replacement; private HTTPS App Installer feed; Store updates; enterprise deployment ring | App Installer offers configurable update behavior [M5]; Store and enterprise channels control their own rollout. Stable publisher/package identity is necessary for replacement [M6]. | Manual: support labor; feed: hosting and release operations; managed channels: submission/admin labor | Prefer a private pilot feed with explicit update acceptance and retained prior artifacts. Brian must choose feed ownership, pilot/stable separation, outage behavior and the person who can halt an update. |

Proceed only after Brian records answers for all four rows, confirms recurring maintenance capacity, and accepts the proposed Windows matrix and device plan. If there is no suitable host or signing/distribution arrangement, defer Windows implementation and retain browser access as its existing product surface. No new customer promise follows from this packet.

## Authorization <redacted>

This assessment authorizes no host purchase, public distribution or signing commitment. No purchase, pricing, package publication, certificate enrollment, signing service subscription or customer message is made or authorized. Brian's answers are required before Windows client implementation starts; choosing an option here does not execute it. Windows client code, build projects, installers and release infrastructure remain future work.

## Sources

Repository evidence is pinned to `57ac82f191d5623689a2d28dc46a822722e0938e`. Inline paths identify the shared product contracts and the limitations of existing iOS coverage. The September product documents are background direction, not Windows device results.

Microsoft primary references below support the proposed packaging/lifecycle choices. No external pages were fetched during this assessment; validate current terms, servicing dates, account eligibility and SDK behavior when Brian selects the host and channel. No prices are asserted.

- [M1: Windows release health](https://learn.microsoft.com/en-us/windows/release-health/windows11-release-information) — available releases and servicing information.
- [M2: Windows 11 Home and Pro lifecycle](https://learn.microsoft.com/en-us/lifecycle/products/windows-11-home-and-pro) — edition-specific lifecycle.
- [M3: Windows 11 Enterprise and Education lifecycle](https://learn.microsoft.com/en-us/lifecycle/products/windows-11-enterprise-and-education) — enterprise servicing lifecycle.
- [M4: MSIX overview](https://learn.microsoft.com/en-us/windows/msix/overview) — package deployment, identity and lifecycle; confirm retained-data behavior on the chosen package.
- [M5: App Installer update settings](https://learn.microsoft.com/en-us/windows/msix/app-installer/update-settings) — feed update behavior and controls.
- [M6: Sign an MSIX package](https://learn.microsoft.com/en-us/windows/msix/package/signing-package-overview) — package signing and publisher trust.
- [M7: Publish Windows apps](https://learn.microsoft.com/en-us/windows/apps/publish/) — Store publication path and operational requirements.
