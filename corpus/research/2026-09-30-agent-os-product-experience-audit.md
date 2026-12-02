---
title: Agent OS live product experience audit and gap map
source: direct browser observation and repository inspection
fetched: 2026-09-30
topics: audit, usability, accessibility, cross-platform, product, evidence
kind: research
corpus_status: historical
applies: planning
---

# The experience today

> Historical record, 2026-11-04. This is a point-in-time study. Its re-check date passed without a re-check, so read it as what was true when it was written.

## Evidence boundary

This is a read-only audit of existing work, not a new mission or a fresh-user onboarding trial. No Build was started, approved, merged, retried, or cancelled. No production settings or grants changed. The handoff dialog was dismissed; existing Build detail was opened through the Builds list instead.

The inspected checkout began at `e25b4edb`. Current `origin/main` and both local and configured HTTPS readiness responses identified `01095159e1150d6062741cb3b5e6e4d2e4cee329` during the audit. Relevant unchanged interface files were compared with main; newly landed workflow/governance code and current research were inspected through `git show origin/main:…`. These identifiers describe the research snapshot, not a claim that this report changed production.

One pair of readiness requests briefly returned HTTP 503; later requests returned ready on the same commit. The audit does not establish the cause, duration, or an availability rate. Browser navigation to loopback was blocked by the browser client; the documented HTTPS address worked normally. No authentication or security warning was bypassed.

Captures are from the current audit at 1280×720 and 390×844. Their exact bytes and SHA-256 hashes are retained in the [capture manifest](2026-09-30-agent-os-product-experience-assets/manifest.json). Screenshots may contain private repository work titles; keep this report within the private repository unless separately reviewed for publication.

## Walkthrough

### 1. Open the configured web address

![The root address opens Director, Brain, and Fleet panels](2026-09-30-agent-os-product-experience-assets/operator-entry.jpg)

**Observed:** the root address opens a multi-column operator cockpit. Navigation uses Director, Missions, Backlog, and System. Engine health and capacity occupy substantial space. The main work surface is empty until work is selected.

**Assessment:** appropriate information may exist for an operator, but this is an expensive first mental model for a new customer. The user must understand system internals before seeing a useful result. The root route and `/work` are two different product entry experiences on the same build, not evidence of different deployments.

**Recommendation:** choose a deliberate consumer entry during productization. Preserve a clearly named operator route for diagnostics. Do not remove operator capability; make its role explicit.

### 2. Open Work

![The live Work list uses a calm hierarchy and three primary destinations](2026-09-30-agent-os-product-experience-assets/work-desktop.jpg)

**Observed:** `/work` presents Work / Builds / Library navigation, a New Work action, and a short Continue list. Titles, repository labels, states, and relative times are visible. Selecting an existing Work opens its Note and saved context.

**Strength:** the primary hierarchy is calm and far more approachable than the cockpit. The list combines readable status words with visual signals.

**Risk:** long operational requests become long or truncated display titles. Work home has no visible project picker or search in the inspected state. Three displayed records are not evidence that only three records exist; pagination is explicit. Search and project selection should be tested as the list grows.

### 3. Ask to open an existing Build

![Opening an existing Build produces a handoff confirmation](2026-09-30-agent-os-product-experience-assets/open-build-confirmation.jpg)

**Observed:** Open Build opens a dialog asking whether to open that Build. It shows repository, “Revision: Existing Build,” accepted context, and “Next: Build detail.” It requires another Open Build action.

**Assessment:** this adds a decision to read-only navigation and uses revision language for a non-revision value. The underlying handler calls the same handoff endpoint used by planning. A future fix must separate navigation from handoff semantics; simply hiding a dialog would not establish correct behavior.

**Recommendation:** one action opens an existing Build. Keep consequence-first confirmation for new planning/execution where required. The read-only audit did not invoke the dialog's confirm action.

### 4. Review an existing candidate

![Build detail distinguishes a candidate from delivery, but the long title dominates](2026-09-30-agent-os-product-experience-assets/build-detail-desktop.jpg)

**Observed:** the inspected Build is Ready to review, explicitly says merged and deployed evidence is still needed, and exposes Merge reviewed change. Its requested endpoint is live. The page also states that an owner must configure a publication destination. Later sections show ten expanded acceptance criteria and a proof summary. A link opens the delivered PR.

**Strength:** the product does not claim that a PR is a live result. Evidence and owner acceptance are separate.

**Risks:** the long truncated title dominates the first screen. Detailed criteria precede the compact proof summary and delivered result link. “Delivery: Confirmed” later refers to the delivered change while the top says delivery is incomplete. Both may reflect correct internal facts, but users must reconcile meanings. “Requested outcome: Confirmed” can also sound stronger than the incomplete requested live endpoint.

The same Build's Source Work field reads “No source Work recorded,” despite navigation from a Work item to its existing Build being available. This establishes a relationship-presentation inconsistency, not a proven database corruption. Check the projection's treatment of derived/legacy Work before selecting a fix.

**Recommendation:** show the result, concise checks, required next step, and precise delivery levels first. Put the full criterion trace behind accessible disclosure. Use specific labels such as candidate produced, checks passed, merged, deployment observed, and accepted by owner.

### 5. Review on a phone-sized viewport

![Build detail at 390 pixels wide](2026-09-30-agent-os-product-experience-assets/build-detail-mobile.jpg)

**Observed:** navigation moves to a bottom bar. The detail page has no horizontal document overflow at 390 pixels. The long title occupies much of the initial viewport, with the merge action visible before the detailed proof.

**Assessment:** reflow and touch navigation are promising. Review prioritization needs work. Phone supervision should not require scrolling through repeated long criteria to find the result.

**Accessibility limits:** no full screen-reader, contrast, zoom, reduced-motion, touch-target, or keyboard-completion audit was performed. No overflow at one width does not prove WCAG compliance. This is browser evidence, not native iPhone proof.

### 6. Find retained material

![Library on a phone-sized viewport](2026-09-30-agent-os-product-experience-assets/library-mobile.jpg)

**Observed:** Library shows Materials, Sections, To review, Sources & imports, and Knowledge & Visuals. It has search and filter controls. The captured list reported 926 materials with a source-attention warning. Searching for “recovery” later changed the count to 187. A Tab press from search moved focus to Filters. These are successful focused interactions, not a complete accessibility test.

The list includes both product documents and standalone icons/reference images. Some retained sources were unavailable, and one coverage message disclosed a source byte limit. The audit did not trigger refresh or import.

**Strength:** search, provenance, review state, and unavailable-source disclosure are useful foundations.

**Risks:** typography differs visibly from Work/Build detail. Multiple sets of navigation, review states, collection actions, and raw assets compete with the basic job of finding useful knowledge. The mobile tab row clips the visible text of a secondary destination; horizontal navigation may work, but discoverability needs testing.

**Recommendation:** a shared visual system and simpler default content view. Keep advanced source management accessible without making it the default reading experience. Make source warnings actionable and scoped to affected results.

## Prioritized findings

Severity describes plausible task impact. Frequency is unknown unless explicitly observed. No finding is a competitor ranking.

| ID | Finding | Severity / confidence | Evidence | Proposed acceptance |
| --- | --- | --- | --- | --- |
| A01 | Root entry and consumer product use different models | High / observed | Steps 1–2; server routes | Supported entry consistently opens the intended product; operator is discoverable separately |
| A02 | Existing-Build navigation asks for handoff confirmation | Medium / observed | Step 3; `configureHandoffDialog` and confirm handler | One navigation action, no planning mutation |
| A03 | Result and concise proof sit behind a long title and expanded trace | High / observed hierarchy; user impact unmeasured | Steps 4–5 | Users find result, checks, and next step within the defined task benchmark |
| A04 | Work relationship is not explained consistently | Medium / observed | Work entry versus Source Work field | Source/derived relationship is understandable and links back correctly |
| A05 | “Confirmed” and “delivery” labels span different levels of completion | High / inferred comprehension risk | Step 4 | Users distinguish PR, merge, live proof, and personal acceptance |
| A06 | Library visual and conceptual density diverges | Medium / observed | Step 6 | Same component language; users find a relevant retained source without knowing ingestion internals |
| A07 | TUI/MCP product vocabulary is incomplete | High for parity / code-backed | Static tool and state inspection | Same product identities, status, and eligible actions across clients |
| A08 | Fresh-account onboarding and commercial readiness are unproven | High / evidence gap | Existing release/commercial plans; no trial here | Supported clean account completes setup and first result without founder intervention |

## Capability and readiness map

| Area | What was established | Qualification / remaining work |
| --- | --- | --- |
| Consumer web | Live Work, Build, and Library reading/navigation | Creation, conflict recovery, visual editing, and destructive actions were not exercised |
| iOS | SwiftUI Work/Builds/Library tabs and native consumer views exist | README still describes transitional operator onboarding; no fresh device runtime audit |
| Native desktop | No app root beyond `apps/ios` found in current main | Web/TUI do not establish a native Mac, Windows, or Linux app |
| API | Product Work mutations and Build explanation coexist with Mission APIs | Full symmetric consumer read/action parity was not established; inspect projections before adding routes |
| TUI | Textual app and product-aware styling exist | Source explicitly retains raw lifecycle rows pending shared Build projection; no interactive TUI trial |
| MCP | Importing transport definitions yielded 49 descriptors, no Work/Build-named tools | Existing operator capabilities are real; consumer task completeness and handshake compatibility need tests |
| Authority/proof | Scope/base binding, candidate checks, recorded review, receipts, private acceptance mechanisms | Do not turn mechanism existence into universal safety or customer usability claims |
| High assurance | Current main includes a stronger bound profile | Version 1 restricts remote execution and automatic merge; not generic cross-platform assurance |
| Identity/governance | Current main includes contract, evaluator, and audit foundations | Foundations do not establish shipped passkey enrollment, recovery, or complete multi-user cutover |
| Commercial | Existing plans cover install, onboarding, billing, support, and customer trials | Plans are not evidence of customers, paid subscriptions, clean install, or profitable support |

Code anchors: [server](../../agentos/server.py), [web behavior](../../agentos/web/work.js), [TUI mapping](../../agentos/tui.py), [MCP definitions](../../agentos/mcp.py), [native root](../../apps/ios/AgentOS/App/RootTabView.swift), and [current-main workflow profile](https://github.com/btmerr/agent-os-v1/blob/01095159e1150d6062741cb3b5e6e4d2e4cee329/agentos/workflow_profiles.py).

## Annotated references

Linear's own before/after navigation comparison (image not included)

**Linear reference:** the official article's comparison reduces emphasis on inactive navigation and changes spacing. Apply the principle of attention hierarchy to Agent OS. Do not copy control sizes without accessibility checks. This is a screenshot of the vendor's published comparison, not an independent test of its authenticated app. [Source](https://linear.app/now/behind-the-latest-design-refresh)

Stripe's documentation groups tasks, reference, and developer tools (image not included)

**Stripe reference:** the inspected documentation gives a clear page purpose, task-based links, stable navigation, and machine-readable access. Apply this to Agent OS's first-result guide and debugging experience. No Stripe account was created or payment operation tested. [Source](https://docs.stripe.com/workbench)

These references complement the existing approved design assets. They do not establish that an Agent OS redesign matches either product's quality. That requires the task and preference tests in the [delivery program](2026-09-30-agent-os-product-experience-delivery.md).
