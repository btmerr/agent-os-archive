---
title: Agent OS cross-platform product experience specification
source: repo synthesis with primary references linked inline
fetched: 2026-09-30
topics: information-architecture, web, native, api, tui, mcp, copy, branding, design
kind: research
corpus_status: historical
applies: planning
---

# One product, several excellent interfaces

> Historical record, 2026-11-04. This is a point-in-time study. Its re-check date passed without a re-check, so read it as what was true when it was written.

This is a proposed target specification. It does not supersede [the current design authority](../../docs/design/DESIGN_SYSTEM.md). Read the [strategy](2026-09-30-agent-os-product-experience-strategy.md) and [observed audit](2026-09-30-agent-os-product-experience-audit.md) for its rationale and limits.

## Product model and information architecture

Retain **Work / Builds / Library** as the compatibility baseline while testing the next direction. The present evidence supports repairing its relationships and interactions before replacing its nouns. Compare alternatives during comprehension sessions; adopt a rename only if it materially improves understanding and Brian selects it. This recommendation does not preselect a visual style or require reopening an already accepted design choice.

| Concept | Meaning to the customer | Relationship and authority |
| --- | --- | --- |
| Workspace | The people and rules under which work happens | Workspace identity and access remain server-owned |
| Project | A coherent product or area of work | Can refer to registered repositories; do not imply atomic cross-repository delivery |
| Work | The durable request and its evolving context | Saved revisions preserve intent; conversation is a view, not the only record |
| Build | A delegated attempt to fulfill saved Work | Projects existing Mission/Run/Review/Receipt facts; do not add a competing lifecycle |
| Result | What this Build produced and what can be inspected | Identifies the exact candidate and its evidence; candidate, merge, deploy, live observation, and owner acceptance remain distinct |
| Library | Useful retained material that can be found and reused | Source, version, freshness, access, and connection to Work stay visible |

Global navigation remains three destinations. Workspace/project selection belongs in a consistent location. Settings, connections, billing, and operator diagnostics sit below primary work navigation. **Needs you** is a cross-project filtered view with a count derived from actual open decisions. It is not a fourth competing system of work.

Every Work detail should answer: What are we trying to achieve? What changed since I last looked? What is happening? What is the next useful action? Where is the result? Use a short editable display title while retaining the exact original request. Do not truncate the only available full title on detail pages.

Note is the written view of Work. Canvas is a spatial view of the same context and revisions, not a second project. Offer Canvas where comparison, layout, or relationships benefit from space. Do not require it to fix a bug. A conversation can help revise Work, but accepted intent must remain findable outside the transcript.

Library should initially favor human-readable research, decisions, specifications, and accepted results. Group supporting images and icons with their parent material. Preserve source completeness through an explicit source-browser view instead of mixing every asset into the default list. Keep local/private scope visible. Missing sources and revoked access must not become stale-but-apparently-current knowledge.

Validate findability with several projects, concurrent Builds, hundreds of retained records, duplicated display titles, and mixed Library content. Users must be able to find a known item, narrow by project or state, distinguish similarly named results, and return with filters and position intact. Search remains permission-scoped and distinguishes an empty result from unavailable sources. Reuse the existing search implementation unless it cannot meet these scenarios.

## The complete journey

### Understand and connect

The first screen explains what Agent OS does, what it needs, and one concrete outcome. Offer a disposable example and a real-repository path. Show requirements as observed states with actionable recovery: repository access, engine access, execution host, and required verification. Do not expose a graph taxonomy or model-routing configuration before the first useful result.

Separate application access from model access and paid usage. Keep provider credentials customer-controlled. Use the accepted passkey-first identity direction when the governance implementation is ready. Do not add a paid identity dependency as a shortcut. State which host will execute work and what leaving or sleeping that host means.

Proposed first-result target: a supported fresh installation reaches an understandable result in 15 minutes, excluding explicit external identity approvals and large repository dependency downloads. Report the end-to-end time as well as these exclusions. A target is not a present claim.

### Describe and delegate

Accept plain language, relevant files, URLs, and selected Library context. Ask only questions whose answers change the outcome, authority, acceptance, or material cost. Retain drafts during navigation and failed saves. Show conflicts as conflicts; do not overwrite another person's revision.

Before a consequential handoff, summarize the requested result, repository, saved revision, important boundaries, verification, and billing route. Explain the immediate action. Use **Start planning** if only planning begins; use **Start Build** if execution begins under existing valid authority. Reserve **Handle it** for a path whose consequence is made clear by the surrounding interface.

Opening an existing Build is navigation. It should need one action and no new handoff approval. A changed scope or authority is a different operation and must retain its existing checks.

### Follow progress and return later

Show the current phase, last observed update, what the system is waiting for, and whether the person needs to act. Distinguish waiting for capacity, model limits, checks, and a human answer. Do not invent completion percentages from narrative activity.

Give users a concise return summary: completed work, important changes, unresolved questions, and the next action. Keep the same Work and Build identities across engine changes and reconnects. A new attempt remains visible under the original Work. Do not infer that an interrupted process resumed successfully.

### Review the result

Lead with the produced result and its current endpoint. For a visible change, include a preview or screenshot from the candidate and a link to the tested interface where available. For code, provide the diff and a short explanation. For research, provide the artifact and source summary.

Use this order:

1. Result and concise change summary.
2. Current delivery state and any blocking requirement.
3. Important review findings and observed checks.
4. The next valid action.
5. Expanded criteria, exact identities, history, and diagnostics.

The action can be placed near the summary but must not imply stronger proof than exists. A merge control is not a deploy control. Personal acceptance is not either one. The server must supply action eligibility; visual hiding alone is not authorization.

### Recover and reuse

A recovery state answers: what stopped, what remains safe, what was saved, and which action can continue it. Name whether retry repeats execution, verification, review, delivery, or only a read. Preserve the request identity across uncertain responses. Show receipt status before offering actions that could duplicate external effects.

Let the person attach accepted results or useful knowledge to later Work with source/version references. Do not automatically turn every conversation into durable policy or learn a rule from a single failure. Corrections to immutable history remain appended successors.

### Change direction and collaborate

Users can clarify ongoing Work, change a material requirement, stop an attempt, and ask for changes to a result. Each interaction explains whether it updates the current attempt or starts a successor. The original accepted intent and previous result remain inspectable. Cost and authority changes remain explicit. Do not label stop/new-attempt behavior as pause/resume, or display unsupported controls.

A teammate can join the intended workspace, identify the active project, understand their permissions, find shared Work, see who owns the next decision, and request changes to an exact result. Comments and activity identify their authors. Concurrent edits preserve both contributions. When another person acts, the current view explains the new state. Removing access removes unavailable actions and restricted content, including cached or deep-linked views. Reuse the accepted identity and governance design; do not create separate product permissions.

Needs you, notifications, and return summaries describe the same underlying work. Group related updates and distinguish unread information from unresolved decisions. Resolved decisions leave the attention count. Respect user, workspace, and device preferences. An old notification opens current authorized state and explains when another person has acted. Preserve the current rule: interrupt for Needs you, Ready to review, or configured consequential terminal failures. Keep required owner-attention escalation intact.

## Shared interface contract

The next implementation should expose the product projections already used by the consumer web UI through an authenticated, versioned API suitable for native, terminal, and MCP clients. Reuse existing projections and error contracts where they fit. The research does not prescribe a second graph or a rewrite of the service.

Minimum shared information:

- Stable workspace, project, Work, Build, and related-record identifiers.
- Product status, raw diagnostic status where appropriate, reason, freshness, and revision.
- Server-computed eligible actions with their consequences and prerequisites.
- Requested endpoint and separately recorded candidate, merge, deployment, live-proof, and acceptance facts.
- Source Work relationship and result/evidence links.
- Known cost components, billing source, budget state, and explicit unknowns.
- Recoverable error code, plain explanation, request identifier, and retry semantics.

**Compatibility:** add product-level routes/fields and documented aliases without removing existing Mission tools. Preserve authenticated actor binding, replay behavior, scopes, approval digests, and exact candidate checks. Run old and new clients against shared fixtures. Deprecation requires a published migration period and observed consumers; no silent rename.

**Consistency:** clients render shared state instead of rebuilding mappings. Any action is revalidated at execution time. A stale client must refresh after a revision/authority conflict. Event reconnects must recover missed state from the server, not assume an uninterrupted stream. An unavailable value must not render as zero or success.

Stripe's retry guidance provides a useful interface precedent, but Agent OS must retain its own limits: receipt-backed replay does not prove exactly-once effects in every external system. [Idempotency](https://stripe.com/blog/idempotency)

## Platform-specific experience

| Capability | Web | Native desktop | Native phone/tablet | TUI/CLI | API | MCP |
| --- | --- | --- | --- | --- | --- | --- |
| Describe and revise Work | Rich text, attachments | Native capture, files, shortcuts | Fast capture; tablet editing | Editor handoff or stdin | Versioned request/revision | Clear create/update tools |
| Follow Builds | Filters, live updates | Background status, windows | Triage and deep links | Keyboard lists and watch | Cursor/events plus snapshots | Compact status/wait results |
| Inspect proof | Diff, preview, evidence | Native review with tool handoff | Readable summary; full detail available | Text diff and links | Structured result references | Bounded summary and drill-down |
| Decide and recover | Consequence-first actions | Same authority, native dialogs | Touch-safe, no accidental approval | Explicit verbs and consequences | Replay-safe typed operations | Same server authority |
| Work with visuals | Full editing | Platform-appropriate tools | Review on phone; editing on tablet | Open or export references | Metadata and artifacts | Structured references; optional supported UI |
| Reuse Library | Search, inspect, attach | Quick capture and search | Read, collect, attach | Search and pipe output | Permission-scoped retrieval | Relevant snippets with provenance |

### Web

Make `/work` the intended consumer entry after an explicit routing migration; retain `/operator` for diagnostics. Do not switch routes as part of research. Design desktop, tablet, and phone layouts from the same content hierarchy. Preserve navigation position, unsaved input, selected filters, and focus when returning.

Use semantic controls, visible focus, predictable dialog dismissal, and status announcements that do not repeatedly interrupt screen readers. Preserve the current design authority's 1440×1024, 768×1024, and 390×844 coverage; add 1280×720 and a 320 CSS-pixel reflow check. Validate zoom, keyboard-only use, reduced motion, and long/localized text. Target WCAG 2.2 AA; screenshots alone cannot certify it. [WCAG](https://www.w3.org/TR/WCAG22/)

Use field measurements where possible. Proposed performance targets follow the Web Vitals “good” ranges: LCP ≤2.5 seconds, INP ≤200 milliseconds, and CLS ≤0.1 at the 75th percentile. These describe interface performance, not model completion time. Loading work should still acknowledge input promptly. [Web Vitals](https://web.dev/articles/vitals)

### Native desktop and mobile

The repository contains an iOS client; a native macOS product was not established. Do not count desktop web as native desktop. The target includes a real Mac companion: project windows, keyboard commands, local context handoff, system notifications, accessibility, and device connection status. Avoid building a new general-purpose IDE.

On phones, prioritize knowing what needs attention, understanding the result, and making a well-informed decision. Keep all evidence reachable, but summarize first. Use deep links to the exact object and return position. A push is a pointer to current server state, not authority to perform a stale action. Ask for notification permission after demonstrating its value.

On iPad, support genuine editing and visual comparison where the task benefits. Use system navigation, text scaling, assistive technology, and platform undo conventions. Preserve a common brand through semantic tokens, language, and results rather than identical chrome. Apple HIG is a reference for the implementation; this study did not run native usability or device accessibility tests. [Apple HIG](https://developer.apple.com/design/human-interface-guidelines/)

Windows/Linux desktop and Android are later explicit platform candidates. Browser access and terminal support remain useful, but do not label them native parity. The delivery roadmap names this distinction and the evidence required before expanding platform maintenance.

### TUI and CLI

Keep interactive terminal navigation and scriptable commands separate. TUI should provide Work, Builds, Needs you, and Library views, visible shortcuts, a help panel, stable selection during updates, readable narrow layouts, and no dependence on color alone. Stopping the viewer must not silently stop a running Build.

CLI should offer useful examples, shell completion, predictable exit codes, explicit noninteractive behavior, stable JSON output, and diagnostics on stderr. Long-running requests return a durable ID. A watch command can detach safely. Commands should explain the next useful action without dumping the full trace. [CLI guidelines](https://clig.dev/)

### API and MCP

Treat developers and agents as product users. Publish one first-result tutorial, generated reference schemas, examples of success and failure, pagination, version compatibility, rate limits, and replay rules. An optional local inspector should connect request IDs with the corresponding Work and Build.

The inspected MCP descriptor list has 49 tools and no Work/Build-named tools. Existing tools remain useful operator capabilities, but this is not the consumer product vocabulary. Add a small, coherent product tool set through the existing authenticated HTTP boundary. Names should correspond to actual jobs, with discoverable IDs and compact results. Do not introduce an authority layer in the MCP adapter.

Retain one HTTP request per MCP call by placing any necessary composition behind the API. Tool descriptions should say whether an action reads, starts planning, executes, changes authority, or delivers. Error results must help the agent recover without retry storms. Validate the selected stable protocol revision and client negotiation; do not treat an arbitrary echoed version as tested support. [MCP tools specification](https://modelcontextprotocol.io/specification/2025-11-25/server/tools), [agent tool design](https://www.anthropic.com/engineering/writing-tools-for-agents)

MCP Apps may offer a rich review surface in capable hosts, but must remain optional. A plain client still needs a complete text/structured workflow. Host rendering does not replace server authorization.

## Visual direction and craft

Identify the latest accepted design reference before implementing visual changes. The formal design system still describes an editorial/indigo direction, while the newer [conversation-workspace study](../../docs/design/conversation-workspace/README.md) explores a ChatGPT-inspired monochrome workspace and says it does not replace production authority. Existing queued C02/C03 explicitly point to that newer direction. This research does not override either record or choose the older palette by default. Reconcile the recorded owner decision, reference manifest, tokens, and dependent fixtures in the same bounded implementation change.

Where direction remains unresolved, compare the applicable baseline with two materially different rendered directions using the same realistic Work, review, Library, and onboarding content. Evaluate hierarchy, legibility, warmth, density, distinctive character, platform fit, and task completion. Brian selects the direction. An already accepted direction does not require another selection. Once selected, ordinary improvements reuse it. Use highly legible typography for instructions and dense lists; long requests must not become oversized display blocks.

Product craft is an explicit delivery requirement: selected visual direction, semantic tokens and platform mappings, component states, editorial vocabulary, app identity, public brand applications, and first-result documentation. Verify the complete journey with real content and rendered builds. Passing functional tests alone does not complete the design requirement.

The main improvement is **hierarchy**: result before apparatus, user task before navigation, decision before diagnostic detail. Library, Work, Build, settings, documentation, and onboarding should use the same type roles, action styles, spacing logic, status language, and focus treatment. Define these once in semantic tokens with native mappings.

Create a small component set around repeated product behaviors: Work composer, list row, result summary, proof summary, decision card, connection state, cost disclosure, recovery panel, empty state, notification, and artifact preview. Include all lifecycle and error states before declaring a component complete. Use content from realistic tasks, including long titles and incomplete evidence.

Motion should explain change: where a result arrived, what expanded, or whether an action completed. Avoid continuously animating agent activity, fake typing, or celebratory effects that imply success before verification. Respect reduced motion. A distinct illustration or brand asset can support the marketing story; it should not occupy the place of a working result.

The brand must also work across the product website, onboarding, documentation, app icon, installer/update experience, and error/support messages. Implement selected applications rather than stop at a brand guideline. Record asset and font licenses. The proposed new name and native Mac target are explicit departures requiring their applicable owner/design decisions before release; the current authority still defers native Mac and names the handoff action Handle it. Reconcile accepted changes and their fixtures before shipping.

Linear's inspected comparison shows how quieter navigation can support content hierarchy. This is a visual reference, not an instruction to copy its colors or small controls. [Reference](https://linear.app/now/behind-the-latest-design-refresh)

## Copy system

Write the consequence first. Use one term for one concept. Explain unknowns without blaming the user. Reserve technical error codes for expandable details and copyable support information. Never soften a real failure into an ambiguous success.

| Moment | Proposed copy | Condition required |
| --- | --- | --- |
| New Work | “What would you like to change?” | Coding-focused onboarding |
| Handoff | “Plan this change using revision 4. No code will change yet.” | The next action is planning only |
| Running | “Checking the changes. Last update 20 seconds ago.” | A real observed check and timestamp |
| Capacity wait | “Waiting for an available runner. Your request is saved.” | A durable request and actual capacity wait |
| Provider limit | “Your provider limit was reached. Work is saved. Continue when it resets, or choose another available provider.” | Only display alternatives authorized for this work |
| Cost | “Software: $X/month. Model usage is billed separately by your provider.” | Actual selected offer, not a placeholder in production |
| Review | “Ready to review. Checks passed for this version. It has not been merged.” | Matching candidate proof |
| Failed verification | “The checks found a problem. Review the failure or ask for a repair.” | Repair is actually available |
| Uncertain save | “We couldn’t confirm the save. Your draft is still here.” | Local draft is retained |
| Concurrent save | “A newer revision was saved. Compare it with your draft before saving.” | Both versions remain accessible |
| Unknown cost | “Provider cost is unavailable. This total is incomplete.” | Some usage is unpriced |
| Stopped | “Stopped. The saved changes remain available to inspect.” | Cancellation is recorded and changes retained |
| Live endpoint incomplete | “Merged. Deployment has not been confirmed.” | Merge receipt exists; live proof does not |

Do not use “secure,” “fully autonomous,” “verified,” or “complete” without the relevant bounded meaning and evidence. A marketing headline may be simple; its supporting text must remain accurate.

For form failures, associate each error with its control, retain input, and provide a navigable summary when several fields fail. [GOV.UK error guidance](https://design-system.service.gov.uk/components/error-summary/)

Documentation needs four connected modes: a first-result tutorial, guides for actual jobs, exact reference, and explanations of the product model. A long API document beginning with an advanced feature is not a beginner tutorial. Keep copy for humans and structured agent documentation aligned. [Diátaxis](https://www.diataxis.fr/start-here/)

## Build and maintain the experience with agents

Brian owns audience, promise, taste, priorities, and consequential product decisions. Agents can gather references, inspect code, explore alternatives, implement components, check contracts, capture screens, and repair observed defects. A specialist becomes worthwhile when repeated direction or craft problems remain despite clear references—not automatically before every change.

Use this production loop for each complete behavior:

1. Write the user outcome, relevant states, constraints, and acceptance method.
2. Inspect current behavior and a few task-relevant references.
3. Explore distinct directions only when direction is unresolved; present concrete alternatives for Brian's selection.
4. Implement one selected direction using shared product contracts and components.
5. Exercise interactions on disposable fixtures; capture actual renders at relevant sizes.
6. Evaluate usability, visual quality, copy, accessibility, correctness, and recovery separately.
7. Fix specific failures. Stop iterating when the accepted criteria pass; reopen only for concrete evidence.
8. Land and, when requested, deploy through the existing release path. Inspect the requested behavior on the deployed build.

Keep factual checks outside the model where possible. Use design critique to identify issues, not to manufacture a numerical quality certificate. Independent agent evaluation can reduce self-praise, but remains fallible. Protect held-out task examples from prompt tuning. [Anthropic harness research](https://www.anthropic.com/engineering/harness-design-long-running-apps)

Maintain a small reusable product implementation package: approved references and tokens, representative content fixtures, component/state examples, cross-surface contract fixtures, visual capture commands, and concise copy rules. Update it with shipped changes. Prove it through one actual product improvement whose implementing agent finds the right references, builds the behavior, runs the focused checks, and produces inspectable rendered evidence. This is part of shipping product work, not a separate framework project.

Use that first completed improvement to measure the whole production loop, including direction, corrections, landing, and the requested endpoint. Record Brian's active minutes, elapsed time, agent costs, and escaped defects. Revise later effort estimates from this evidence; independent agent approval alone does not establish design quality.

Proposed review budget: at most two critique-and-repair passes before reassessing the brief or unresolved decision. This does not permit shipping a failed requirement. Measure human correction time, model/infra spend, and escaped defects per completed behavior. Do not adopt elaborate orchestration because it produces more activity.

Do not spawn additional agents under the repository's current no-delegation rule unless Brian explicitly authorizes that work. The roles above can be performed sequentially. Preserve approved task state in the existing task record so long work does not lose design decisions during context changes.

## Acceptance scenarios

- A user creates Work on web, sees the same revision through API/MCP, and reviews its Build on mobile.
- A TUI reconnect shows the same status and action eligibility as web, including a stale-permission rejection.
- Opening an existing Build performs navigation without starting planning or asking for execution approval.
- A lost network response does not create a duplicate Work, Build, decision, or external effect on retry.
- An engine limit saves progress and discloses the billing consequence of an alternative; no silent paid fallback occurs.
- Long titles, multiple criteria, no evidence, failed proof, and changed candidates remain understandable on narrow screens.
- A library attachment identifies its source version; a revoked or stale source is not presented as fresh authority.
- A completed candidate cannot be confused with an unobserved deployment or personal acceptance.
- Keyboard and assistive-technology users can complete the same core journey without gesture-only controls.
- Native, web, API, CLI, and MCP contract tests consume the same lifecycle fixtures and reject invalid authority.
- An invited reviewer joins the correct workspace, requests changes to an exact result, and sees another person's action without duplicating it; removed members cannot reopen restricted content.
- Mid-run clarification, material scope change, stop followed by continuation, and post-review changes preserve the original request and show the correct successor/authority behavior.
- Several updates for one Build, multiple devices, disabled push, and disconnected re-entry produce useful grouped attention without confusing unread messages with unresolved decisions.
- At realistic history sizes, duplicate titles and multiple projects remain distinguishable; filters, selection, and return position survive navigation.

These are required future product tests, not tests executed by this research task. Research verification and live observations are recorded separately in the audit.
