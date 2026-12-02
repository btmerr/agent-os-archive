# Building excellent interfaces with agents

## Recommendation

Agent OS should feel like a place to think and make progress. Its new web interface should use the familiar structure of ChatGPT: a quiet sidebar, a generous central column, a clear composer, and results that can open beside the conversation. It should keep Agent OS’s existing Work, Builds, and Library model. This makes the visual reset substantial while preserving the product’s useful objects and their history.

The strongest opportunity is the transition from asking to inspecting. A person should be able to express an outcome, see the result, make a precise correction, and understand what happens next. Conversation carries intent. Note and Canvas hold the work. Builds expose delegated activity. Library holds accepted knowledge and visuals. Each result remains connected to its originating Work.

For agent-assisted interface development, the recommended method is a small, repeatable loop: establish the user job; inspect the product and references; define states and constraints; create an editable design; build the relevant behavior; inspect the running result; fix observed defects. Tools improve that loop when they carry the right context between steps. A long list of tools does not establish design quality.

## Evidence and limits

This study combines current product documentation, original human–AI interaction research, direct visual inspection of ChatGPT’s publicly accessible web interface, and Agent OS’s current design and API files. Sources were checked on 14 September 2026. Product documentation establishes advertised behavior. It does not establish that a product is objectively the most usable or most loved.

The Microsoft study behind its human–AI interaction guidelines evaluated the guidance with 49 design practitioners across 20 AI products. That is a stronger basis for general interaction principles than a vendor’s product announcement. It predates contemporary coding agents, so it should guide questions and evaluation rather than prescribe a modern agent screen verbatim.[1](https://www.microsoft.com/en-us/research/publication/guidelines-for-human-ai-interaction/)

The competitive set was selected for relevant interaction patterns: ChatGPT, Claude, Cursor, and Linear. The study does not rank their popularity, retention, or customer satisfaction. It did not inspect private customer work, run a representative usability study, or benchmark live agents against one another. Recommendations below are design judgments grounded in the cited evidence. Their effect on Agent OS users still needs to be measured.

## What established products teach

| Reference | Supported observation | Application to Agent OS |
| --- | --- | --- |
| ChatGPT | The inspected public interface puts new conversation and search in a left sidebar and gives the composer the central working area. | Start Work with a single clear input. Keep navigation available but quiet. |
| ChatGPT Work and Codex | OpenAI distinguishes conversation from work that produces a reviewable result. Codex exposes more developer detail. | Keep intent and finished output prominent. Reveal technical evidence when the person is reviewing it. |
| Claude Artifacts | Substantial content has a dedicated window beside the conversation, with editing and versions. | Give Note and Canvas a stable place beside the discussion. |
| Cursor | Agent work includes changes, checkpoints, and ways to steer ongoing work. | Put change review, preserved history, and specific recovery near the relevant Build. |
| Linear | Agent identity, state, immediate acknowledgment, and human responsibility are explicit. | Acknowledge acceptance, expose the current state, and keep the accountable person visible. |

The first row is a direct observation of the logged-out ChatGPT page, not a claim about every account or platform. The other rows are grounded in current first-party documentation.[2](https://learn.chatgpt.com/docs/use-chatgpt) [3](https://support.claude.com/en/articles/9487310-what-are-artifacts-and-how-do-i-use-them) [4](https://cursor.com/docs/agent/overview) [5](https://linear.app/developers/aig)

### ChatGPT: make the next action obvious

The useful visual pattern is restraint. Navigation occupies a narrow, stable column. Content has generous margins. The composer is easy to recognize. Outline icons, a limited type hierarchy, and neutral surfaces leave most of the attention available for the task. Agent OS can closely resemble that composition while retaining its own name, content, and product model.

OpenAI’s guidelines for interfaces embedded in ChatGPT emphasize consistent typography, spacing, minimal visual treatment, and compatibility with the host composer. Those rules govern embedded plugins. Agent OS is a standalone product, so they are relevant references rather than a binding specification. The proposed Inter typeface and Agent OS navigation are explicit standalone design choices.[6](https://developers.openai.com/plugins/concepts/ui-guidelines)

A pure chat stream would be insufficient for Agent OS. A person returning after several hours needs the current result and its status, not a requirement to reread every message. The proposed home therefore adds a restrained recent-work list below the composer. It shows the next useful state without becoming a dashboard of counters.

### Claude: make the output an object

Claude’s artifact documentation separates substantial reusable content from the main conversation. It describes a window on the right, targeted edits, a version selector, export, and ways to work with several artifacts. These capabilities establish the value of a persistent result surface. They do not mean that every answer needs a panel.[3](https://support.claude.com/en/articles/9487310-what-are-artifacts-and-how-do-i-use-them)

For Agent OS, the result opens when the person selects it. Note supports reading and editing. Canvas supports spatial work, preview, and feedback attached to a specific object. Closing either returns to the conversation with the draft intact. On a narrow screen, the result takes the available space and has a clear return control. It should not compress both surfaces into unreadable columns.

### Cursor: keep control close to the change

Cursor documents file checkpoints and direct steering of an active agent. Its checkpoint restore affects files without erasing the conversation. Its April 2026 interface release also describes a browser design mode that targets particular UI elements. These are useful examples of correction tied to a concrete object or point in work.[4](https://cursor.com/docs/agent/overview) [7](https://cursor.com/changelog/3-0)

Agent OS should adopt the principle of precise correction. Selecting a frame and adding a note removes the need to describe an ambiguous location. Review should name the affected project, present the change, show the relevant checks, and distinguish accepting a result from publishing it. File restoration, graph history, and release state must retain their existing semantics.

### Linear: make agent state a product fact

Linear’s guidelines call for clear agent identity, unobtrusive acknowledgment, observable state, respect for disengagement, and a clear delegation model. Its integration guidance separately specifies acknowledgment and session freshness behavior. Those are implementation requirements for Linear; its ten-second acknowledgment deadline should not be treated as a universal UX target.[5](https://linear.app/developers/aig) [8](https://linear.app/developers/agent-best-practices)

Agent OS should show accepted, Building, Needs you, Ready to review, Finished, Couldn’t finish, and Stopped as distinct states. An animation cannot establish that a Build is progressing. A connection failure cannot establish that it stopped. A successful local check cannot establish that a change is live. These distinctions should be visible without exposing the internal graph vocabulary in everyday work.

## How agents produce better interfaces

### Give the agent a specific job and observable outcome

“Make it world class” is an aspiration. It does not tell an agent which decision to simplify, which behavior to preserve, or which reference details matter. A useful brief names the person, the job, the key states, and what a successful interaction looks like. It also names the degree of resemblance wanted from a reference.

For this proposal, the core job is: start or resume a Work item, inspect what an agent produced, make a correction or decision, and return later without losing context. The visual reference is ChatGPT’s composition and restraint. The product constraints are Agent OS’s Work / Builds / Library vocabulary, revision-aware changes, explicit authority, and existing release controls.

The practical input packet should be short enough to use: one current screen, the relevant route and components, one or two strong references, realistic content, required states, and accepted constraints. Add more context when it changes a decision. Keep historic proposals separate from current authority.

### Carry design structure through Figma

Figma’s MCP documentation describes structured context such as frames, components, layouts, variables, and tokens. It explicitly warns that the server does not automatically produce perfect final code or know an organization’s conventions. Code Connect and variable syntax can help the agent reuse real components.[9](https://developers.figma.com/docs/figma-mcp-server/mcp-vs-agent/)

For Agent OS, editable design should retain native text, meaningful frame names, Auto Layout where children have a structural relationship, and component instances where reuse helps. Screenshots remain useful references and evidence. They should not be passed off as an editable interface system.

Start with one representative screen and one real control. Check the render before repeating the pattern. This catches missing fonts, incorrect component properties, zero-width text, and layout assumptions early. Keep the design and code aligned on the important dimensions and tokens. Do not expect an import tool to remove the need for judgment.

### Build complete interactions in bounded steps

A good implementation slice ends in a usable behavior. For example: open a result, edit its note, return to the conversation, and verify that the draft remains. That slice tests information architecture, layout, persistence, and focus together. Building every static screen before testing any transition allows a mistaken interaction model to spread.

Use the existing frontend stack unless a requirement demands a change. Agent OS already has JavaScript modules for Work, Builds, and API access. A new visual shell does not by itself justify a new framework, a new persistence system, or a second backend model. The preview uses plain HTML, CSS, and JavaScript to make the design easy to inspect and transfer.

Keep example data explicit. A sample “Ready to review” screen is valuable design material. It is not evidence that an agent ran, a test passed, or a release happened. The connected product must derive those claims from its authoritative records.

### Evaluate the running experience

Anthropic’s March 2026 engineering account reports that explicit design criteria and iterative evaluation improved its frontend outputs. It also reports evaluator leniency, non-monotonic improvement, increased complexity, and cases where evaluation overhead was unnecessary. This is a vendor engineering case study, not proof that more agents or more iterations always produce better interfaces.[10](https://www.anthropic.com/engineering/harness-design-long-running-apps)

The recommendation is to separate construction from evaluation in the work sequence. Inspect the actual browser state against the brief. Check the primary flow, the relevant failure path, the compact composition, keyboard use, and the relation between each control and its consequence. Use an independent evaluator when the risk or uncertainty warrants it and delegation is authorized. A numeric self-score is not a substitute for evidence.

The useful critique is specific: “Closing the result erased the draft,” “The decision is off-screen at this size,” or “This label says draft but accepts the result.” Each observation leads to a concrete repair. Stop repeating a check once it passes unless something relevant changes.

## The proposed Agent OS experience

### Work home

Work opens with “What would you like to work on?” and a large composer. Project context sits inside the composer controls. Suggestions provide concrete starting points, and recent Work items sit below with their current state. The sidebar contains Work, Builds, Library, projects, recent work, and subordinate account access.

The home does not require a person to understand the agent fleet, graph schema, execution pipeline, or model routing before starting. Those facts have a place when they affect a decision. The main screen should spend attention on the person’s goal.

### Work conversation and result

The conversation keeps the request, short action summaries, selected context, and next decision together. Substantial output appears as a named result that opens beside the conversation. A person can switch between Note and Canvas without creating another Work item. The composer remains in the conversation, and the result has a stable close control.

The Canvas is a work surface. It contains a functioning three-step first-run example, design notes, and attached feedback. It supports selection, movement, zoom, and a keyboard alternative for movement. It does not add decorative graphs of agent activity. The note view makes the written intent directly editable.

### Builds and review

Builds is a focused list grouped by the decision a person may need to make. Needs you and Ready to review are easy to find. Ordinary Building state stays calm. Every row leads back to the associated Work and result. Filtering retains the person’s chosen view.

Review places example file changes and checks beside the discussion. The accepting action names its destination: Library. Publishing is a separate consequence. A connected implementation must show the release gate’s actual result and deployed version before claiming that a change is live.

### Library and settings

Library makes accepted knowledge and visuals easy to revisit. It can also show explicitly identified references, without pretending those are accepted output. Every item returns to its Work so the rationale, edits, and provenance remain available. Settings contains appearance and account or system access rather than competing with the primary navigation.

The preview includes light and dark appearance, search, project selection, context references, renaming, note download, and a connection-loss example. These are part of evaluating a coherent product experience. They do not imply that production integrations have been replaced.

## State, authority, and recovery

Google’s People + AI Guidebook recommends balancing automation with user control and allowing people to adapt, edit, or turn off AI output. It also asks products to explain the value and expected impact of feedback. The implication here is that a correction should have an obvious target and an honest acknowledgment.[11](https://pair.withgoogle.com/chapter/feedback-controls/)

| Moment | What the person needs to know | Product behavior |
| --- | --- | --- |
| Draft | Where the work and its context will go | Keep project and attachments beside the composer. |
| Handoff | The exact Work version, scope, and effect | Present a concrete handoff. Starting planning does not mean publishing. |
| Building | What changed recently and what remains | Use actual milestones. Keep stop and follow-up actions available where supported. |
| Needs you | The exact decision and the effect of waiting | Show the choice in context. Keep it available until resolved. |
| Ready to review | What changed and what was checked | Put the result, diff, and appropriate action together. |
| Finished | What was accepted, saved, or deployed | Name the completed outcome and link its evidence. |
| Failure | What succeeded, what failed, and what survived | Preserve the draft and offer the specific supported recovery. |
| Reconnect | Whether the last visible state is still current | Reconcile with the server before enabling a consequential action. |

Avoid a universal “Approve” button. Approving a plan, accepting a visual, opening a draft pull request, and publishing a release have different effects. Their labels and previews must express those effects. Routine reversible edits should remain direct; an approval dialog belongs at a real authority or consequence boundary.

The interface should expose concise rationale, sources, actions, uncertainty, and results. It should not promise hidden model reasoning. This narrows the broader transparency language found in some vendor guidance to information the product can reliably provide.

## Visual and responsive specification

| Element | Proposed treatment | Reason |
| --- | --- | --- |
| Desktop navigation | 260 px sidebar; narrower at intermediate widths | Familiar orientation without dominating the workspace. |
| Main composer | Up to 736 px; 25 px corner radius | A recognizable input with room for context and multiple lines. |
| Typography | Inter; restrained weights; 32 px home title; 14–15 px reading text | Clear hierarchy without ornamental display type. |
| Surfaces | White content, near-white navigation, soft gray input | Separate places quietly. |
| Primary action | Near-black fill with white label | Strong enough to find without adding a second visual theme. |
| Status | Words and icons; restrained green, amber, or red | Meaning remains available without color alone. |
| Result panel | Side by side on wide screens; one focused surface on compact screens | Preserve readable content and usable controls. |
| Motion | Short transitions; reduced-motion support | Support orientation without making activity theatrical. |

These numbers are design choices for this proposal, not measured universal optima or a claim of exact ChatGPT source tokens. The current public ChatGPT screenshot informs the composition. The result uses Agent OS content and licensed Lucide icons, with no copied OpenAI branding.

WCAG 2.2’s minimum target-size criterion uses 24 by 24 CSS pixels with stated exceptions. Larger controls are often easier to use, so important compact controls should aim above that minimum. The criterion is a floor, not proof of comfortable interaction.[12](https://www.w3.org/WAI/WCAG22/Understanding/target-size-minimum.html)

Persistent composers and toolbars must not completely obscure keyboard focus. That matters especially for the result pane and Canvas. The design should be checked with keyboard navigation, text resizing, and the software keyboard on a real phone before production acceptance.[13](https://www.w3.org/WAI/WCAG22/Understanding/focus-not-obscured-minimum)

## Implementation in the existing product

The repository currently declares Work / Canvas / Builds as the product direction. Its API module already exposes the main resources and operations needed for this layout. The new design can use those existing contracts; it should not infer authority from frontend state.

| Proposed interaction | Inspected existing function or resource | Integration requirement |
| --- | --- | --- |
| Find and open Work | `listWork`, `getWork` | Use server records and preserve pagination. |
| Create a Work item | `createWork` | Bind the selected repository and validated request. |
| Save Note or Canvas | `reviseWork` | Preserve `base_revision_digest`; send the intended content patch. |
| Hand off to planning | `handleWork` | Bind the saved revision digest; keep CSRF protection. |
| Inspect delegated work | `listBuilds`, `getBuild` | Use the existing Build projection over durable records. |
| Continue a planning conversation | `getConversation`, `replyToPlanning` | Use the actual conversation and accepted replies. |
| Resolve a decision | `answerDecision` | Use the real decision ID and allowed choices. |
| Recover a Build | `retryBuild`, `retryPlanningJob` | Use only the recovery action the backend offers. |

This is a read of the current code contract, not a live API verification. General assistant conversation, exact visual selection payloads, stopping at a safe boundary, and accepted Library operations need focused integration checks against their governing modules. The design preview does not prove those integrations. Production adoption must also preserve the shared meaning of states across web and native consumers.

## How to judge the result

The first acceptance task should be simple and uncoached: ask someone to start Work, find its result, request a targeted change, inspect review, and return after navigating away. Observe where they hesitate and what they believe each action will do. Ask them what is saved, what is still running, and whether anything is live. A polished screenshot cannot answer those questions.

Measure completion and errors for those tasks, the ability to identify the next required decision, draft loss, recovery success, and confusion between accepted and deployed work. Collect a baseline from the current interface before setting improvement targets. Do not invent percentage gains or use time spent chatting as a proxy for productive work.

Browser verification should cover the normal path and the failures most likely to undermine trust: blank input, long titles, empty search, disconnect, stale revision, repeated action, canceled handoff, and interrupted work. A production implementation also needs real server evidence for concurrency and authority boundaries. The preview can validate local interaction design while leaving those claims explicitly open.

The design is ready for a practical review when the key screens are editable, the prototype behaves coherently, the relevant wide and compact states have been inspected, and each visible action has a clear effect. “World class” remains a standard to work toward through use and refinement, rather than a label established by one generation pass.

## Sources

1. Saleema Amershi and colleagues, Microsoft Research. [Guidelines for Human-AI Interaction](https://www.microsoft.com/en-us/research/publication/guidelines-for-human-ai-interaction/). CHI 2019, May 2019. Original research; basis and limitations of general interaction guidance.
2. OpenAI. [Use ChatGPT](https://learn.chatgpt.com/docs/use-chatgpt). Current documentation, accessed 14 September 2026. Conversation, Work, reviewable outputs, and Codex distinctions.
3. Anthropic. [What are artifacts and how do I use them?](https://support.claude.com/en/articles/9487310-what-are-artifacts-and-how-do-i-use-them). Current help documentation, accessed 14 September 2026. Dedicated result surface, editing, versions, and export.
4. Cursor. [Cursor Agent](https://cursor.com/docs/agent/overview). Current documentation, accessed 14 September 2026. Checkpoints, steering, and agent interaction.
5. Linear. [Agent Interaction Guidelines](https://linear.app/developers/aig). Living documentation, accessed 14 September 2026. Identity, state, acknowledgment, and delegation.
6. OpenAI. [UI guidelines](https://developers.openai.com/plugins/concepts/ui-guidelines). Current plugin documentation, accessed 14 September 2026. Minimal visual treatment, typography, spacing, and host context. Applied here as a standalone-product reference.
7. Cursor. [New Cursor Interface](https://cursor.com/changelog/3-0). 2 April 2026. Agents Window and direct browser design annotation.
8. Linear. [Interaction Best Practices](https://linear.app/developers/agent-best-practices). Current developer documentation, accessed 14 September 2026. Acknowledgment, session freshness, and durable activities.
9. Figma. [What the MCP sends vs. what the agent does](https://developers.figma.com/docs/figma-mcp-server/mcp-vs-agent/). Current developer documentation, accessed 14 September 2026. Structured design context and automation limits.
10. Prithvi Rajasekaran, Anthropic. [Harness design for long-running application development](https://www.anthropic.com/engineering/harness-design-long-running-apps). 24 March 2026. Vendor engineering case study; evaluation criteria, iteration, limitations, and overhead.
11. Google PAIR. [Feedback + Control](https://pair.withgoogle.com/chapter/feedback-controls/). People + AI Guidebook, accessed 14 September 2026. Feedback, correction, and control.
12. W3C. [Understanding SC 2.5.8: Target Size (Minimum)](https://www.w3.org/WAI/WCAG22/Understanding/target-size-minimum.html). Current WCAG 2.2 explanatory document, accessed 14 September 2026. Target dimensions and exceptions.
13. W3C. [Understanding SC 2.4.11: Focus Not Obscured (Minimum)](https://www.w3.org/WAI/WCAG22/Understanding/focus-not-obscured-minimum). Current WCAG 2.2 explanatory document, accessed 14 September 2026. Persistent UI and keyboard-focus visibility.
14. OpenAI. [ChatGPT public web interface](https://chatgpt.com/). Direct visual and DOM observation of the logged-out start screen, 14 September 2026. Private evidence copy: `proof/chatgpt-reference.png`.
15. Agent OS repository. `docs/design/DESIGN_SYSTEM.md`, `docs/design/work-canvas-builds/reference-manifest.json`, `agentos/web/work.html`, `agentos/web/work.css`, and `agentos/web/work-api.js`. Local source inspection, 14 September 2026. Current product nouns, frontend stack, and existing API contracts. No live API or deployment claim.
