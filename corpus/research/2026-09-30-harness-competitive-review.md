---
title: Agent OS competitive landscape after OpenAI DevDay 2026
source: https://learn.chatgpt.com/docs/sign-in-with-chatgpt
fetched: 2026-09-30
topics: competitors, harness, strategy, commercialization, secure-code, audit, risk, sign-in-with-chatgpt
kind: research
corpus_status: historical
applies: planning
---

# Agent OS after DevDay: competitors, gaps, and ways to win

> Historical record, 2026-11-04. This is a point-in-time study. Its re-check date passed without a re-check, so read it as what was true when it was written.

Research snapshot: 30 September 2026. Agent OS code baseline: `59a5339c48ee2c8e3091940a5d3af0625754b099`.

**Recommendation:** compete on how well Agent OS helps people get useful, verified results from coding agents. Give product execution equal strategic weight to feature differentiation: clear onboarding, coherent workflows, thoughtful design, plain copy, dependable recovery, and less effort to supervise work. Combine that experience with credible security controls and useful audit records. Agent OS does not need an exclusive feature to earn customers.

This is a market hypothesis, not a validated demand claim. A promising first audience is engineering owners and small teams who want less work between a request and a trustworthy result. Small B2B suppliers and agencies answering customer security questions are one concrete segment to test. An assurance-focused product is an option, not the only viable position. Feature overlap with Warp, Devin, Kilo or Vorflux does not rule out winning through a better complete experience.

**There is useful differentiation, but no demonstrated exclusive feature or durable moat yet.** A promising technical combination is approval-bound scope, the newly landed high-assurance profile, exact-candidate proof, private acceptance checks, causal records, and explicit delivery state. Parts of that combination remain narrow or weaker than the strongest possible sales claim. Signed portable evidence, complete multi-user governance and qualified cross-platform isolation are still missing. These limits matter for truthful claims; they do not make uniqueness a condition for commercialization. This research establishes neither a competitor usability ranking nor an Agent OS experience advantage. Those require observed use of comparable workflows.

**Final freshness update:** the comparison includes the high-assurance profile and governance foundation that landed while this review was in progress. They are counted at their actual implemented scope; this is not a live-production qualification.

## 1. Confirmed competitor set

OpenAI announced the expanded program at DevDay on **29 September 2026**. Its current directory identifies **16 relevant products: 12 in the plan-usage partner group, including Lovable marked coming soon, plus four open-source integrations**. This review adopts all 16 as Agent OS's competitor cohort. They are not all coding harnesses; the table distinguishes direct competitors from adjacent products. [OpenAI recap](https://openai.com/index/devday-2026-recap/) [Official partner directory](https://learn.chatgpt.com/docs/sign-in-with-chatgpt.md)

Five additional apps appear in the directory as **sign-in only**: Airtable, Canva, GitLab, HubSpot and Supabase. They are not part of this 16-product plan-usage cohort. In particular, Hyperagent is a separate product entry from Airtable. The existing Lovable ChatGPT app is not evidence that its coming-soon plan-usage integration has launched. [Directory categories](https://learn.chatgpt.com/docs/sign-in-with-chatgpt.md)

| Competitor | Competitive category | Plan-use status in OpenAI's directory |
| --- | --- | --- |
| [Amp Code](https://ampcode.com/) | Direct: coding agent and team platform | Listed; app/account conditions apply |
| [Conductor](https://www.conductor.build/) | Direct: multi-harness workspace | Listed; app/account conditions apply |
| [Devin / Cognition](https://devin.ai/) | Direct: software engineering and security platform | Listed; app/account conditions apply |
| [Kilo Code](https://kilo.ai/) | Direct: open coding and enterprise platform | Listed; app/account conditions apply |
| [OpenCode](https://opencode.ai/) | Direct: open coding harness | Listed; app/account conditions apply |
| [Pi by Earendil](https://pi.dev/) | Direct: minimal extensible agent harness | Listed; app/account conditions apply |
| [T3 Code](https://t3.codes/) | Direct: open multi-harness control surface | Listed; app/account conditions apply |
| [Warp / Warp Factories](https://www.warp.dev/) | Direct: development and software-factory platform | Listed; app/account conditions apply |
| [Hermes Agent / Nous Research](https://hermes-agent.nousresearch.com/) | Adjacent: persistent general-purpose agent | Listed; app/account conditions apply |
| [OpenClaw](https://openclaw.ai/) | Adjacent: self-hosted personal/team agent platform | Listed; app/account conditions apply |
| [Hyperagent](https://www.hyperagent.com/) | Adjacent: persistent team-agent workspace | Listed; app/account conditions apply |
| [Vorflux](https://vorflux.com/) | Direct: managed autonomous software engineering | Listed; app/account conditions apply |
| [Dactyl](https://dactyl.dev/) | Adjacent: native mobile app builder | Listed; app/account conditions apply |
| [Lovable](https://lovable.dev/) | Adjacent: full-stack web app builder | Coming soon |
| [Notion](https://www.notion.com/) | Adjacent: collaborative knowledge and team-agent platform | Listed; app/account conditions apply |
| [Vercel / v0 and agent infrastructure](https://vercel.com/) | Adjacent and infrastructure: application building and release platform | Listed; app/account conditions apply |

OpenAI itself is a **strategic baseline outside the 16-partner count**. Codex Cloud, the Agents API, and Codex Security compete with significant parts of Agent OS. Ignoring the platform supplier would produce a misleading strategy. The current Codex Security setup documents repository scanning, environment configuration, and security-review workflows. [Codex Security Cloud setup](https://learn.chatgpt.com/docs/security/setup.md)

### What the announcement changes

Identity and model-plan usage are distinct permissions. Eligible Plus/Pro use shares the user's existing allowance; it does not create a fresh pool of inference. Apps can charge for their own software and infrastructure. OpenAI's documented self-service flow covers open-source/local apps; paid or remotely hosted products must request access. **Do not base Agent OS's commercial economics on unapproved subscription access.** Agent OS's existing Codex CLI adapter is not the same as a registered Agent OS Sign in with ChatGPT integration. [Developer quickstart](https://developers.openai.com/siwc/quickstart.md) [Plan usage and limits](https://help.openai.com/en/articles/20001542-using-your-chatgpt-plan-in-other-apps-and-sites)

The preview is also not the entire API: it requires streamed, non-stored requests and restricts hosted tools and several request fields. Local tools and locally coordinated child agents are distinct from hosted Responses capabilities. A connector must handle expiry, limits and explicit payment choices without discarding work. v0 already documents that it pauses eligible generation at a ChatGPT limit and requires an explicit switch to v0 credits; some auxiliary operations still use v0 credits. [Preview limitations](https://developers.openai.com/siwc/token-sharing-open-source/preview-limitations.md) [v0 plan-use behavior](https://v0.app/docs/chatgpt)

The strategic effect is that access to good models and bring-your-own-subscription setup becomes less scarce. Charging for a wrapper or token arbitrage becomes harder. Charging for a dependable workflow, enforceable controls, useful evidence, or a specialized outcome remains possible. This is an inference from the program and competitors' products, not a forecast of prices or adoption.

## 2. Research method and evidence limits

- The competitor cohort comes from OpenAI's first-party directory, not an inferred logo list or an independent directory.
- Each of the 16 products was researched through first-party product documentation, official repository material, security references or vendor product statements. The source registry contains **99 cited primary references**. The captured research also includes discovery indexes and larger official documentation collections; those collections were inspected selectively, not claimed to be read exhaustively line by line.
- The combined catalog contains **144 rows: 80 from the earlier Agent OS inventory, two newly landed Agent OS capabilities/foundations, 61 additional market capability groups, and one proposed signed-evidence extension**. It is a superset of the material capabilities found in this review, not an inventory of every command, model SKU, template or integration brand. A superset is a research map, not a recommendation to build every row.
- Agent OS main was fetched and frozen at `59a5339c48ee2c8e3091940a5d3af0625754b099`. The final freshness check caught high-assurance profile commit `71689450` and governance foundation commit `0fc2e215`, followed by checkpoint `59a5339c`, landing during this research. Their code and updated contracts were inspected and credited in F081/F082 and the affected existing rows. The latest Linux-core owner decisions were read separately. Unmerged work and the rest of the queued roadmap are not counted as implemented.
- Agent OS claims were checked against code and contracts, especially review selection, containment claims, protected acceptance, evidence export, identity, Programs and delivery. This review did not run product trials, security attacks, sign-in integrations, customer workloads, or competing products.
- Vendor documentation establishes a **documented feature**, not verified security, performance, adoption or a certification that we independently audited. Absence from the inspected material means **unknown**, not absent. Where a vendor explicitly scopes a feature, that qualification is retained.

Files:

- [Competitor register](2026-09-30-harness-competitive-review-competitors.json): the defined cohort, profiles, limits and source IDs.
- [Complete capability comparison](2026-09-30-harness-competitive-review-features.csv): all 144 rows, all 16 competitors, Agent OS status, code pointers and existing roadmap mapping.
- [Primary source registry](2026-09-30-harness-competitive-review-sources.json): source IDs, exact URLs, date and capture identifiers.

### Reading the comparison

Competitor cells use `D` = documented analogue, `P` = partial/related capability, `E` = documented external integration or extension, `A` = announced/coming soon, `R` = retired, and `?` = not established. Each positive cell includes its source ID. `D` does not imply identical semantics or equivalent enforcement. A planning approval is not a cryptographic scope binding; a transcript is not a complete causal audit; a container is not proof that every phase or credential is isolated.

Agent OS statuses use the prior catalog's meanings: Implemented, Partial, Staged, Foundation, and Missing. Missing means no corresponding finished product path was established in the reviewed implementation. Provider CLIs may expose underlying abilities that Agent OS does not yet govern or present as a product.

**Do not calculate competitive scores from these counts.** Feature granularity, source depth, plan tier and product scope vary. There are 73 implemented Agent OS rows, 24 partial, 10 foundations and 37 missing in this expanded comparison; these are classifications, not a readiness percentage.

## 3. What each competitor does

### Amp Code

**Position:** A broad coding product with specialist models, cloud development machines, shared projects, team configuration, and mobile continuation.

**Documented strengths:** Specialist tools; cloud workspaces; team sharing; passkeys and enterprise identity; provider routing; SDK and project shipping.

**Limits and qualifications:** Current Tools documentation says tools run without approval by default and points to custom policy plugins. Self-hosted execution documentation does not imply a customer-operated Amp control plane. Shipping can be prompt-driven; do not infer a cryptographically bound release gate.

**Implication for Agent OS:** High overlap in daily development, team administration, and agent operation. Mobile access, multi-model work, and team controls are not Agent OS differentiators.

Sources: [amp-tools](https://ampcode.com/docs/tools) · [amp-workspaces](https://ampcode.com/docs/collaborate/workspaces) · [amp-orbs](https://ampcode.com/docs/orbs) · [amp-shipping](https://ampcode.com/docs/orbs/shipping) · [amp-security](https://ampcode.com/security).

### Conductor

**Position:** A Mac-oriented workspace layer that runs multiple coding harnesses and moves branch-based work through review and pull requests.

**Documented strengths:** Claude Code/Codex/Cursor/OpenCode; parallel workspaces; terminals; diff comments; checks; issue-to-PR flows; local and cloud execution.

**Limits and qualifications:** Its documentation describes the app as free, with provider usage billed separately. Local agents use the Mac user's permissions; cloud workspaces use Vercel-hosted Linux sandboxes and can receive secrets and approved local access.

**Implication for Agent OS:** A direct price and usability threat to a paid agent-management shell. Agent OS needs demonstrable acceptance and governance value beyond worktrees and a cleaner queue.

Sources: [conductor-workflow](https://www.conductor.build/docs/concepts/workflow) · [conductor-harness](https://www.conductor.build/docs/reference/harnesses) · [conductor-security](https://www.conductor.build/docs/reference/security-and-permissions).

### Devin / Cognition

**Position:** An end-to-end engineering platform with delegated sessions, reusable operating knowledge, security investigation, and enterprise deployment options.

**Documented strengths:** Parallel managed sessions; playbooks; knowledge; APIs and integrations; reusable security profiles; threat-model-led security scans; validation and fix PRs; self-hosted workers.

**Limits and qualifications:** Security Swarm distinguishes confirmed, false-positive and inconclusive validation. Mandatory profiles restrict lower-level overrides, but profile changes generally apply when sessions next boot or wake. Self-hosted workers and dedicated enterprise offerings require separate deployment scrutiny.

**Implication for Agent OS:** One of the strongest direct competitors. Generic secure-code generation, security remediation, audit logs, or customer-owned runners are not sufficient differentiation.

Sources: [devin-capabilities](https://docs.devin.ai/work-with-devin/advanced-capabilities.md) · [devin-profiles](https://docs.devin.ai/product-guides/security-profiles.md) · [devin-swarm](https://docs.devin.ai/work-with-devin/security-swarm.md) · [devin-outposts](https://docs.devin.ai/cloud/outposts/overview.md) · [devin-admin-security](https://docs.devin.ai/admin/security.md).

### Kilo Code

**Position:** An open coding platform spanning editors, CLI, cloud agents, model access, code review, and enterprise administration.

**Documented strengths:** VS Code/JetBrains/CLI; multi-model gateway and BYOK; custom modes; automated reviews; dependency triage; organization policies; identity and audit controls.

**Limits and qualifications:** Published sandboxing is labeled experimental. The Deploy documentation is retained for existing users but says the product is ending and unavailable to new users; do not count that as a current general deployment advantage.

**Implication for Agent OS:** A strong rival for provider-neutral enterprise coding. Agent OS cannot differentiate simply by open model choice, spend reporting, audit logs or security-agent branding.

Sources: [kilo-index](https://kilo.ai/docs) · [kilo-enterprise](https://kilo.ai/enterprise) · [kilo-security](https://kilo.ai/docs/deploy-secure/security-reviews) · [kilo-automate](https://kilo.ai/docs/automate) · [kilo-deploy-retired](https://kilo.ai/docs/deploy-secure).

### OpenCode

**Position:** An open coding harness with configurable agents, providers, tools, permissions, and multiple client surfaces.

**Documented strengths:** Build/Plan modes; custom primary agents and subagents; per-agent models; fine-grained tool permissions; external-directory controls; MCP and extensibility; local/provider choice.

**Limits and qualifications:** Tool allow/ask/deny rules are not proof of OS containment for every child process. Product extensibility can supply features beyond this research snapshot; undocumented enterprise guarantees remain unknown.

**Implication for Agent OS:** A low-cost and extensible generator underneath or alongside Agent OS. It is both a competitor and an existing execution integration.

Sources: [opencode-index](https://opencode.ai/docs/) · [opencode-agents](https://opencode.ai/docs/agents/) · [opencode-permissions](https://opencode.ai/docs/permissions/).

### Pi by Earendil

**Position:** A small terminal agent and embedding toolkit designed to be adapted through packages, extensions, skills and prompts.

**Documented strengths:** Provider/subscription choice; session resume and branching; structured streams; RPC/SDK; extensible tools and interface; project trust and current MCP configuration.

**Limits and qualifications:** Current documentation supersedes older descriptions that say Pi has no MCP. Project trust controls resource loading; tools and extensions still use process permissions unless externally isolated. Do not treat the working folder as a security boundary.

**Implication for Agent OS:** Competes on simplicity and customization. A strong integration candidate for a separate assurance layer; Agent OS should not duplicate its terminal ergonomics.

Sources: [pi-readme](https://raw.githubusercontent.com/earendil-works/pi/main/packages/coding-agent/README.md) · [pi-index](https://raw.githubusercontent.com/earendil-works/pi/main/packages/coding-agent/docs/index.md) · [pi-security](https://raw.githubusercontent.com/earendil-works/pi/main/packages/coding-agent/docs/security.md) · [pi-sessions](https://raw.githubusercontent.com/earendil-works/pi/main/packages/coding-agent/docs/sessions.md) · [pi-models](https://raw.githubusercontent.com/earendil-works/pi/main/packages/coding-agent/docs/models.md) · [pi-extensions](https://raw.githubusercontent.com/earendil-works/pi/main/packages/coding-agent/docs/extensions.md).

### T3 Code

**Position:** A free, open control surface for installed coding agents, spanning desktop, browser, iOS and Android.

**Documented strengths:** Multiple provider CLIs; subscription accounts; remote access; server-owned execution; Git/PR context; durable intent and checkpoint architecture; packaged installation.

**Limits and qualifications:** The README calls the project early and warns of bugs. Agent permissions depend on the selected provider and host; remote control is not proof of independent release assurance.

**Implication for Agent OS:** Makes multi-agent dashboards and mobile access difficult to charge for on their own. Its durable-intent architecture also weakens claims that persistence alone is special.

Sources: [t3-readme](https://raw.githubusercontent.com/pingdotgg/t3code/main/README.md) · [t3-guide](https://t3.codes/) · [t3-internals](https://raw.githubusercontent.com/pingdotgg/t3code/main/docs/internals/overview.md).

### Warp / Warp Factories

**Position:** A terminal and agent platform with configurable software factories, shared infrastructure, multiple harnesses and enterprise controls.

**Documented strengths:** Triage/spec/build/review workflows; definitions as code; multi-harness stages; event/schedule triggers; scoped secrets; self-hosted execution; dashboards; benchmarks; reviewed improvement proposals.

**Limits and qualifications:** Factory documentation calls the review agent's verdict advisory and leaves final action with people. Self-hosting moves execution, while Warp retains the control plane and run data. Native policies, plugins and custom gates may extend that baseline.

**Implication for Agent OS:** The closest broad platform rival. Agent OS must be narrower and prove stronger acceptance/release invariants, not claim to have invented software factories or measured agent improvement.

Sources: [warp-enterprise](https://docs.warp.dev/enterprise) · [warp-security](https://docs.warp.dev/enterprise/security-and-compliance/security-overview) · [warp-factory](https://docs.warp.dev/factories/) · [warp-factory-flow](https://docs.warp.dev/factories/how-factories-work/) · [warp-factory-security](https://docs.warp.dev/factories/infrastructure-and-security/) · [warp-factory-bench](https://docs.warp.dev/factories/benchmarks/) · [warp-harnesses](https://docs.warp.dev/platform/harnesses/).

### Hermes Agent / Nous Research

**Position:** A persistent assistant with learned skills, cross-session memory, many communication channels and several execution backends.

**Documented strengths:** Autonomous skill creation/reuse; memory and recall; browser/voice/media tools; MCP; routines; delegation; local/container/remote backends; provider routing and fallback.

**Limits and qualifications:** The upstream product documents command approvals and container options. Agent OS's existing Hermes adapter is classified uncontained, so upstream options do not establish the adapter's safety. Learning features are not automatically governed enterprise policy.

**Implication for Agent OS:** Competes for persistent automation and knowledge work; can also provide execution capability. Memory and skills are shared market features, not an Agent OS moat.

Sources: [hermes-overview](https://hermes-agent.nousresearch.com/docs/) · [hermes-features](https://hermes-agent.nousresearch.com/docs/user-guide/features/overview/) · [hermes-security](https://hermes-agent.nousresearch.com/docs/user-guide/security) · [hermes-skills](https://hermes-agent.nousresearch.com/docs/user-guide/features/skills).

### OpenClaw

**Position:** A self-operated gateway for agents, channels, devices, memory, tools, and scheduled work.

**Documented strengths:** Messaging channels; mobile/device nodes; model choice; browser and command tools; skills/plugins; cron and webhooks; multi-agent routing; optional sandbox backends; security diagnostics.

**Limits and qualifications:** Official guidance defines one trusted boundary per gateway, not hostile multi-tenant isolation. Tool sandboxing is off by default, and the gateway remains on the host. Explicit elevation can run outside a sandbox.

**Implication for Agent OS:** Strong competition for self-hosting and personal automation. Agent OS's plausible advantage is repository-change authority and evidence, not merely running locally or exposing a security checklist.

Sources: [openclaw-features](https://docs.openclaw.ai/concepts/features) · [openclaw-security](https://docs.openclaw.ai/gateway/security) · [openclaw-sandbox](https://docs.openclaw.ai/gateway/sandboxing) · [openclaw-readme](https://raw.githubusercontent.com/openclaw/openclaw/main/README.md).

### Hyperagent

**Position:** A workspace for persistent AI roles, reusable skills and knowledge, recurring jobs, connected apps and shareable results.

**Documented strengths:** Role/model/tool configuration; projects and Library; knowledge profiles; scoped integrations; browser sessions; schedules; delegation; exact write-approval previews; documents and interactive outputs.

**Limits and qualifications:** Conversational Ask first is documented as behavioral oversight, not adversarial isolation. Standard schedules have separate read-only/ask-before-write controls; approved writes execute the previewed action. Do not conflate the two surfaces.

**Implication for Agent OS:** A direct rival for the general team-agent direction. Exact-action approvals, persistent roles and shared libraries are not unique; software-release proof is the more relevant Agent OS specialty.

Sources: [hyperagent-overview](https://www.hyperagent.com/docs/concepts/how-hyperagent-fits-together) · [hyperagent-config](https://www.hyperagent.com/docs/concepts/agents/configuration) · [hyperagent-tools](https://www.hyperagent.com/docs/tools) · [hyperagent-schedules](https://www.hyperagent.com/docs/concepts/agents/invocations/schedules) · [hyperagent-delegation](https://www.hyperagent.com/docs/concepts/agents/invocations/other-agents) · [hyperagent-workspaces](https://www.hyperagent.com/docs/concepts/teams/team-agents).

### Vorflux

**Position:** A managed cloud engineering service aimed at taking requests through planning, real-stack execution, testing and pull requests.

**Documented strengths:** Dedicated environments; multi-repository setup; snapshots; parallel orchestration; cross-lab adversarial review; live branch previews; phone review; assisted onboarding.

**Limits and qualifications:** The manifesto mixes present workflow claims and future goals; its token-allocation vision is explicitly unfinished. Public technical documentation is thinner than the larger platforms, so runtime guarantees and comparative performance remain unverified.

**Implication for Agent OS:** A close competitor to Agent OS's stated philosophy. Cross-provider review and outcome-first delivery cannot be claimed as unique ideas.

Sources: [vorflux-manifesto](https://vorflux.com/manifesto) · [vorflux-privacy](https://vorflux.com/privacy-policy/) · [vorflux-terms](https://vorflux.com/terms-of-service/).

### Dactyl

**Position:** A prompt-driven builder for native iPhone, iPad and Android applications, with immediate previews and a publishing workflow.

**Documented strengths:** SwiftUI source; browser and device preview; real device capabilities; authentication/data services; source ownership; install and app-store workflow; ChatGPT plan connection.

**Limits and qualifications:** The cross-platform renderer and publishing path are vendor-described, not tested here. Building native apps is a specialized product capability, not evidence of general repository governance or code security.

**Implication for Agent OS:** Strong in a focused app-building niche that Agent OS does not yet deliver. Partner or verify outputs rather than reproduce its simulator, renderer and publishing stack first.

Sources: [dactyl-home](https://dactyl.dev/) · [dactyl-workspace](https://dactyl.dev/docs/workspace/) · [dactyl-architecture](https://dactyl.dev/blog/how-dactyl-works/).

### Lovable

**Position:** A natural-language application builder with design, managed backend, deployment, testing, security checks and enterprise governance.

**Documented strengths:** Plan/visual design; templates/components; generated backend; Git integration; browser tests; quick/deep security scans; identity and publishing policies; audit exports; deployment-specific trust pages.

**Limits and qualifications:** OpenAI lists ChatGPT plan sharing as coming soon; the existing ChatGPT app is a different integration. Trust pages report observed facts and do not certify compliance or block deployment. Enterprise audit retention is documented as 13 weeks with export options.

**Implication for Agent OS:** A stronger security competitor than its builder label suggests. Customer-facing trust pages already exist; Agent OS needs private, portable, generator-independent change evidence with enforceable acceptance.

Sources: [lovable-overview](https://docs.lovable.dev/introduction/welcome.md) · [lovable-plan](https://docs.lovable.dev/features/plan-mode.md) · [lovable-cloud](https://docs.lovable.dev/features/cloud.md) · [lovable-testing](https://docs.lovable.dev/features/testing.md) · [lovable-security](https://docs.lovable.dev/features/security.md) · [lovable-enterprise](https://docs.lovable.dev/introduction/lovable-for-enterprise.md) · [lovable-trust](https://docs.lovable.dev/features/trust-center.md) · [lovable-git](https://docs.lovable.dev/integrations/github.md).

### Notion

**Position:** A documents, databases and knowledge workspace with personal and shared background agents.

**Documented strengths:** Rich shared knowledge; connected-app search; recurring/event-driven agents; delegation; independent agent permissions; activity history; ownership controls; enterprise audit and model governance.

**Limits and qualifications:** Custom Agents require a Notion Business or Enterprise plan. Agent access can differ from an invoking person's access; the documented editor-access checks and sharing controls matter. It is not a general code execution/release harness.

**Implication for Agent OS:** Competes for where teams define and supervise work. Integrate with its planning and knowledge surfaces; do not build a full Notion replacement.

Sources: [notion-agents](https://www.notion.com/help/custom-agents) · [notion-security](https://www.notion.com/help/custom-agents-security-features) · [notion-ai](https://www.notion.com/help/notion-ai-faqs).

### Vercel / v0 and agent infrastructure

**Position:** A broad build-and-deploy ecosystem. v0 is the directly relevant app-building surface; Vercel adds hosting and agent infrastructure.

**Documented strengths:** Design-to-code; browser/terminal tools; versions and Git; managed deployments; databases/integrations; agent sandbox; model gateway; durable workflows; enterprise administration.

**Limits and qualifications:** v0's ChatGPT route covers eligible OpenAI responses; images, delegated subagents and supporting work may still consume v0 credits. Hitting a plan cap pauses generation rather than silently switching AI responses to paid credits.

**Implication for Agent OS:** Competes in creating and shipping apps while also being a potential infrastructure supplier. Agent OS should verify delivery across destinations rather than recreate a hosting cloud.

Sources: [v0-index](https://v0.app/docs) · [v0-agent](https://v0.app/docs/agentic-features) · [v0-chatgpt](https://v0.app/docs/chatgpt) · [v0-security](https://v0.app/docs/security) · [v0-enterprise](https://v0.app/docs/enterprise) · [vercel-sandbox](https://vercel.com/docs/vercel-sandbox) · [vercel-gateway](https://vercel.com/docs/ai-gateway) · [vercel-workflow](https://vercel.com/docs/workflow).

## 4. The feature superset

The CSV is the complete 144-row inventory. This table summarizes its scope and the decision it creates for Agent OS.

| Capability family | Features included in the combined market | Agent OS position | Recommended treatment |
| --- | --- | --- | --- |
| Intent and planning | Natural-language tasks, repository exploration, editable plans, explicit scopes, goals, reusable roles, backlog intake. | Much is implemented; exact scope/base binding is a strength. | Keep the authoritative plan/result contract; improve clarity rather than add more planning ceremony. |
| Agent and model choice | Multiple engines, per-role models, specialist agents, subscriptions, BYOK, local models, gateways, routing and fallbacks. | Engines and routing exist; customer sign-in/provider governance remains incomplete. | Integrate supported access; do not compete on the count of models. |
| Developer surfaces | Terminal, web, editor integrations, Mac/Windows/Linux desktop, iOS/Android, remote continuation and diff feedback. | Web, TUI and iOS exist; broad native/editor parity does not. | A responsive review/control surface plus integrations is sufficient for the proposed niche. |
| Execution infrastructure | Local/remote workers, cloud sandboxes, prepared environments, snapshots, pause/resume, multiple repositories and capacity controls. | Worktrees, bounds and configured remote hosts exist; Linux/cloud execution productization is unfinished. | Qualify a small supported placement set and integrate compute providers. |
| Automation and orchestration | Recurring/event work, agent teams, dependent tasks, retained context, handoffs, pipelines and recovery. | Standing goals and durable workflow exist; Programs are not connected end to end. | Finish dependencies when demanded by acceptance workflows; avoid a broad factory race first. |
| Permissions and identity | Tool policy, exact action previews, scoped secrets, role controls, SSO, passkeys, directory sync and current access checks. | Strong foundations; complete multi-user governance and a general effect gateway are missing. | Core niche requirements, with the existing passkey-first plan preserved. |
| Runtime security | Process/filesystem/network boundaries, approved destinations, controlled credentials and organization security profiles. | Supported write/verification controls; executor reads and general cross-platform qualification remain limitations; high assurance now forces local scoped egress. | Close supported-path gaps before a stronger security claim. |
| Verification and review | Commands, browser tests, visual artifacts, criteria, reviewer feedback, private acceptance and fresh-candidate checks. | Significant implementation; an opt-in high-assurance profile now requires no-fallback provider separation on its supported path. | Make acceptance independent of the generator and difficult to weaken. |
| Security findings | Threat models, vulnerability scans, dependency reachability, secrets/PII, SBOMs, triage, validation and remediation. | Mostly absent as an integrated product. | Integrate strong scanners and their evidence instead of building a competing discovery engine first. |
| Audit and release evidence | Run records, configuration provenance, finding history, exports, current-deployment claims, SIEM and portable verification. | Local causal history and private exports exist; signing and safe portable verification do not. | Main differentiation investment, with explicit integrity and completeness limits. |
| Application creation | Design import, visual editing, templates, managed backend, native app generation, previews and publishing. | Can govern coding work; turnkey builders are not delivered. | Compete as the acceptance layer for outputs, not another Lovable/Dactyl/Vercel. |
| Knowledge and reuse | Docs/tables, memory, source retrieval, shared skills, plugin distribution, cross-thread recall and generated code wikis. | Library and memory controls are substantial; broader collaboration and distribution are missing. | Reuse existing knowledge systems and retain provenance. |
| Measurement and business operations | Cost, adoption, budgets, benchmarks, improvement loops, onboarding, support, billing and procurement material. | Good observational analytics; customer operating proof and actual review-effort measurement are incomplete. | Measure the niche's value and ship a dependable customer lifecycle. |

Concrete source anchors for this union include [Warp Factories](https://docs.warp.dev/factories/), [Devin capabilities](https://docs.devin.ai/work-with-devin/advanced-capabilities.md), [Kilo Enterprise](https://kilo.ai/enterprise), [OpenCode agents](https://opencode.ai/docs/agents/), [Pi documentation](https://raw.githubusercontent.com/earendil-works/pi/main/packages/coding-agent/docs/index.md), [T3 Code](https://raw.githubusercontent.com/pingdotgg/t3code/main/README.md), [Lovable](https://docs.lovable.dev/introduction/welcome.md), [v0](https://v0.app/docs), [Dactyl](https://dactyl.dev/), [Notion agents](https://www.notion.com/help/custom-agents), and [Hyperagent configuration](https://www.hyperagent.com/docs/concepts/agents/configuration). Row-level evidence in the CSV resolves the narrower claims.

## 5. What Agent OS is missing

The missing/partial lists below are complete for the **62 added comparison rows**. The prior 80-row inventory still carries its own limits, notably Programs, Linux-cell execution, general executor isolation, connector devices, reviewer evaluation, orientation maps and measured owner effort. The CSV includes all of them so existing component work is not mistaken for delivered parity.

### Missing in the added market comparison (37)

| ID | Capability | Gap or limit | Existing roadmap |
| --- | --- | --- | --- |
| X001 | Official ChatGPT sign-in and plan-use integration | Existing Codex CLI use is not a registered Agent OS integration with consent, model discovery and quota recovery. | E23 |
| X003 | Explicit per-request billing route and quota recovery UX | Usage reporting exists; the new end-user ChatGPT-plan route and consent to a paid alternative are not implemented. | E23 E30 |
| X005 | Windows desktop client | No Windows desktop product target found. | E16 |
| X006 | Linux desktop client | A Linux core proposal and terminal interface are not a desktop client. | E16 |
| X007 | Android supervision app | Current native client is iPhone/iPad, not Android. | E18 |
| X008 | Native macOS supervision app | Desktop web and terminal exist; no native Mac product target is delivered. | E18 |
| X009 | VS Code and JetBrains-style IDE extensions | HTTP/MCP integration is not an installed editor experience. | E16 |
| X010 | Integrated interactive terminal and code editor | Run streams and terminal cockpit are observational/control surfaces, not a full browser editor and PTY workbench. | E11 |
| X015 | Governed plugin and skill package distribution | Corpus retrieval and skill suggestions exist; a customer plugin registry with governed installation/updates is not delivered. | E07 E14 |
| X017 | Agent Client Protocol adapter | No general ACP adapter found in the reviewed Agent OS runtime. | E16 |
| X018 | Voice, audio and dictation controls | No product-wide voice control path established in the current web/native clients. | E18 |
| X020 | Integrated image, audio and video generation | Agents may use external tools, but Agent OS has no dedicated governed media-generation product surface. | E28 |
| X021 | Slack, Teams and messaging-channel work intake | APNs decisions and GitHub ingress exist; a broad messaging-agent connector layer does not. | E16 E18 |
| X023 | Coordinated multi-repository change and test environment | Repository enrollment and portfolio views do not provide one atomic cross-repository delivery outcome. | E12 |
| X026 | Passkey-first customer login and recovery | Typed identity and authorization contracts have landed; passkey enrollment, session and recovery product paths remain undelivered. | E05 |
| X027 | Enterprise SAML/OIDC single sign-on | Provider/principal tables are not a shipped enterprise identity-provider integration. | E05 |
| X028 | SCIM provisioning and managed groups | Membership administration exists; automated enterprise directory lifecycle is not implemented. | E05 |
| X032 | Enterprise procurement, support and security review package | Threat-model documentation is not a third-party audit, contractual support offering or operating SLA. | E22 E30 |
| X033 | Enterprise SIEM and audit-log forwarding | Private exports and APIs exist; a supported SIEM delivery integration is not established. | E29 |
| X034 | Customer-verifiable signed evidence and offline verification | Typed audit/checkpoint validators have landed, but they explicitly do not persist records or verify signatures. Evidence exports remain locally integrity-checked. | E04 |
| X035 | Codebase threat modeling and deep vulnerability scans | Security-role presets and generic verification do not provide an integrated vulnerability finding lifecycle. | E03 E25 |
| X036 | Dependency vulnerability reachability and remediation deadlines | No complete dependency-alert triage and SLA tracking product path was found. | E03 E08 |
| X038 | Generated-app authorization and database-access review | Workspace access controls do not constitute security analysis of a generated app's authorization and data policies. | E03 |
| X039 | Exploit validation, severity triage and retested fixes | Private behavioral acceptance is narrower than an integrated security investigation and finding workflow. | E03 E25 |
| X040 | Software inventory / bill of materials | Changed-file manifests identify a change; they do not supply a dependency inventory or SBOM product. | E03 E29 |
| X041 | Security exceptions, false-positive disposition and owner workflow | General decisions exist; a typed finding/exception workflow is not delivered. | E03 E08 |
| X042 | Import external scanner findings and security integrations | Generic commands can run tools; ingestion, normalization and lifecycle of external findings are not a product. | E03 E29 |
| X043 | Deployment-specific human and machine-readable trust page | Private evidence packs and opt-in probes exist; a customer-facing continuously refreshed trust endpoint does not. | E04 E21 E29 |
| X046 | Reusable design systems, components and starter templates | A design system for Agent OS itself is not a customer application-builder design-system product. | E28 |
| X048 | Managed application backend: database, auth, storage, functions | Agent OS's own PostgreSQL store is not a hosted backend for generated customer applications. | E28 |
| X050 | Shareable running preview per branch | Recorded screenshots and local capture are not managed live preview deployments for arbitrary apps. | E21 E28 |
| X051 | Git forges beyond GitHub | The current delivery and webhook foundation is GitHub-specific. | E16 E21 |
| X052 | Linear and Jira issue-to-agent workflows | Graph backlog and GitHub integration are not native issue-system connectors. | E16 E18 |
| X056 | Customer entitlements, billing, support and offboarding | No complete commercial customer lifecycle was found in the current product. | E30 |
| X059 | Inline code completion and editor code actions | Agent OS governs delegated changes; it does not ship an inline coding completion engine or IDE code-action product. | E16 |
| X060 | Opt-in language-server diagnostics | Static repository observations exist; a live language-server integration in the product is not established. | E16 |
| X062 | Managed model gateway with a common inference API | Agent OS routes coding engines; it is not a general-purpose inference proxy product. | E16 E23 |

### Partial in the added market comparison (22)

| ID | Capability | Gap or limit | Existing roadmap |
| --- | --- | --- | --- |
| X002 | User-facing model subscriptions, BYOK and local endpoint setup | Provider CLIs can hold credentials and OpenCode can route models; no finished unified customer setup flow was found. | E22 E23 |
| X004 | Clean-account installation, setup, updates and first-result demo | CLI/package and doctor exist; the repository release-productization plan remains unfinished. | E22 |
| X011 | Inline diff comments sent back to the coding agent | Recorded review and Work feedback exist; a complete line-anchored comment-to-agent workflow was not established. | E10 E11 |
| X012 | Uniform mid-tool pause, edit, approve and resume | Cancel/retry and Brain steering exist; adapter-wide per-tool interruption and edited-action rebinding remain work. | E09 |
| X013 | Conversation branching and continuation across clients | Brain branch steering and provider resume exist; a general multi-provider conversation tree UI is not delivered. | E09 E18 |
| X014 | General tool-call authorization gateway | Current broker covers a narrow draft-PR operation rather than all external tools and effects. | E06 |
| X016 | Embeddable agent SDK and structured event protocol | Agent OS exposes REST/MCP; a documented embeddable client SDK is a distinct missing integration product. | E16 |
| X019 | General browser/computer use with human takeover | Contained browser assertions exist; interactive browser account use and general desktop takeover are broader capabilities. | E09 E28 |
| X022 | General customer-authored schedule and event automations | Standing goals and internal schedules exist; generic customer workflow triggers are not a finished product. | E12 E27 |
| X025 | Unified scoped secret and credential provisioning | GitHub token handling and narrow provider grants exist; general customer-controlled secret use remains unfinished. | E06 E23 |
| X029 | Custom permission roles and independent human approval groups | Native memberships plus pure permission/risk/approval-obligation evaluators exist. Full person-based approval consumption and end-to-end client/effect enforcement remain incomplete. | E05 |
| X030 | Organization-wide approved model/provider endpoints | Engine policy and capability routing exist; complete customer provider governance and managed endpoint UX are missing. | E07 E23 |
| X031 | Per-user/team budgets and central billing administration | Mission bounds and usage reporting exist; full customer account entitlements and organizational spend controls do not. | E20 E30 |
| X037 | Secret/PII scanning and send/publish protection | Selective output redaction exists; universal content protection and findings are not established. | E03 E04 |
| X045 | Figma/screenshot-to-code and visual editing workflow | Design framing and browser captures exist; no integrated design import and iterative app-editing surface is delivered. | E28 |
| X047 | Native mobile app generation, device preview and publishing | Mac repository execution and the Agent OS iOS client are not a turnkey customer mobile-app builder. | E21 E28 |
| X049 | General app hosting, domains, deployment environments and rollback | Fixed static publication and Agent OS self-deployment do not provide a general customer hosting platform. | E21 |
| X053 | Rich shared documents, structured data and generated reports | Work notes and Library materials exist; collaborative structured documents and presentation building are broader products. | E28 |
| X054 | Multiplayer project collaboration and shared agent operation | Native memberships and common records exist; full multi-user interaction, ownership and recovery cutover is not shipped. | E05 E18 |
| X055 | Community templates and reusable workflow marketplace | Library and repeated-work suggestions are foundations, not a distribution marketplace for executable workflows. | E14 E16 |
| X058 | Reviewed self-improvement proposals tied to failed runs | Brain goals, failure retrieval and skill suggestions exist; a evaluated end-to-end improvement loop is incomplete. | E15 E26 |
| X061 | Conversation compaction with retained branch history | Provider sessions and scoped memory exist; a uniform visible cross-provider compaction policy is not delivered. | E15 |

### Foundation in the added market comparison (3)

| ID | Capability | Gap or limit | Existing roadmap |
| --- | --- | --- | --- |
| X024 | Customer-provisioned cloud workspaces with snapshot/sleep/resume | Portable contracts and remote hosts exist; a qualified self-service cloud-workspace product is unfinished. | E02 E23 |
| X044 | Turnkey full-stack application generation | Product planning checks and execution components exist; a complete application-builder Program is not delivered. | E12 E28 |
| X057 | Repeatable multi-configuration benchmark product | Calibration components and historical trials exist; no finished customer benchmark dashboard and controlled rollout workflow. | E20 E26 |

### The gaps that matter most for this niche

1. **Qualify the newly landed assurance mode.** E01 now has a connected high-assurance implementation: versioned approval binding, protected acceptance, forced scoped egress and no same-provider review fallback. Finish customer/end-to-end qualification and explicit supported-path reporting. Version 1 is local-macOS and draft-first; ordinary lanes keep their prior semantics.
2. **Evidence a customer can verify without the Agent OS server.** Complete evidence bytes, safe redacted views, signed checkpoints and an offline verifier with separately stated integrity, completeness, attribution and freshness. Existing roadmap: E04.
3. **Current human authority at the effect boundary.** Complete person-based approvals, role/recovery migration and narrow action grants across supported provider effects. Existing roadmap: E05–E07.
4. **Qualified containment and credential boundaries.** Prove supported host/engine combinations rather than inheriting a provider's marketing claim. Existing roadmap: E02, E06, E23–E25.
5. **Scanner ingestion and test ownership.** Normalize existing security findings and protect owner acceptance checks from weakening. Do not equate a passing scanner, reviewed PR or green unit suite with absence of vulnerabilities. Existing roadmap: E03, E25.
6. **Practical adoption and measured value.** Fresh-account setup, recovery, current CI/repository integration and actual active reviewer effort. Existing roadmap: E20, E22.
7. **Sanctioned model access.** Confirm Agent OS eligibility for Sign in with ChatGPT and build the allowed integration. Its own authorization system remains separate from a customer's model-provider identity. Existing roadmap: E23, E30.

The existing 30 roadmap proposals remain useful. This research changes their commercial emphasis; it does not add another backlog or silently start implementation. E03 should prioritize integrations and authoritative disposition. E16 should prioritize connections to tools customers already use. E12's broad orchestration, E14's marketplace-style reuse, and E28's application-builder ambitions should follow evidence of demand rather than become launch prerequisites.

## 6. What is differentiated today, if anything?

### Credible present mechanisms, with bounded claims

| Agent OS mechanism | Why it may matter | Strongest competitive counterexample | What can honestly be claimed |
| --- | --- | --- | --- |
| Complete approved Mission plus immutable starting commit in one binding | A changed request cannot quietly inherit old approval. | Hyperagent exact write previews; Devin mandatory profiles; Warp spec review. | Agent OS has a specific implemented scope/base binding. Equivalent cryptographic end-to-end binding was not established for the cohort; that is a research gap, not proof nobody has it. |
| Approval-bound high-assurance profile | Selects stronger checks without silently inheriting weaker legacy authority. | Devin mandatory security profiles; Warp multi-stage review; Vorflux cross-lab review. | Implemented local-macOS profile requires protected acceptance and different-provider review, forces scoped egress, and disables automatic merge. An equivalent full binding was not established for the cohort; no exclusive or universal superiority claim follows. |
| Candidate identity tied to observed verification and delivery | Reduces stale-proof and changed-candidate acceptance errors. | Lovable ties trust observations to the published version; T3 has checkpoints and durable intent. | Agent OS's exact-candidate mechanism is a useful part of an acceptance contract. Version-aware evidence itself is not unique. |
| Owner-authored protected acceptance | Separates expected behavior from checks a candidate can weaken. | Competitors run tests and validations, but an equivalent private owner-suite contract was not established in the reviewed material. | A narrow implemented Python/macOS verification feature, not universal secret test isolation or a security guarantee. |
| Causal graph connecting authorization, work, proof, review and effects | Supports reconstructing why a particular change was accepted or blocked. | T3's transactional event/receipt architecture; enterprise audit logs; Kilo finding activity reports. | The integrated change record is valuable. Event sourcing, audit trails and truthful lifecycle distinctions are shared ideas. |
| Explicit candidate, merged, deployed, observed and accepted states | Makes incomplete delivery visible rather than equating a PR with success. | Kilo explicitly does not mark a vulnerability fixed just because a remediation PR exists; Lovable refreshes deployment-bound claims. | Agent OS's completion contract is useful, but outcome honesty is not an exclusive position. |
| Customer-operated authority and history | Can avoid a mandatory vendor-hosted control plane for sensitive change records. | Pi, OpenCode, OpenClaw and T3 can run locally; Devin and Warp offer customer execution infrastructure. | The combination of customer-held authority with release assurance may distinguish Agent OS from hosted factory products. It does not eliminate model-provider data exposure or trusted-host risk. |

Code anchors: [agentos/mission.py](https://github.com/btmerr/agent-os-v1/blob/59a5339c48ee2c8e3091940a5d3af0625754b099/agentos/mission.py), [agentos/approval_persistence.py](https://github.com/btmerr/agent-os-v1/blob/59a5339c48ee2c8e3091940a5d3af0625754b099/agentos/approval_persistence.py), [agentos/manifest.py](https://github.com/btmerr/agent-os-v1/blob/59a5339c48ee2c8e3091940a5d3af0625754b099/agentos/manifest.py), [agentos/runner/verify.py](https://github.com/btmerr/agent-os-v1/blob/59a5339c48ee2c8e3091940a5d3af0625754b099/agentos/runner/verify.py), [agentos/protected_acceptance.py](https://github.com/btmerr/agent-os-v1/blob/59a5339c48ee2c8e3091940a5d3af0625754b099/agentos/protected_acceptance.py), [agentos/evidence.py](https://github.com/btmerr/agent-os-v1/blob/59a5339c48ee2c8e3091940a5d3af0625754b099/agentos/evidence.py), [agentos/intent_trace.py](https://github.com/btmerr/agent-os-v1/blob/59a5339c48ee2c8e3091940a5d3af0625754b099/agentos/intent_trace.py), and [agentos/build_delivery.py](https://github.com/btmerr/agent-os-v1/blob/59a5339c48ee2c8e3091940a5d3af0625754b099/agentos/build_delivery.py), [agentos/workflow_profiles.py](https://github.com/btmerr/agent-os-v1/blob/59a5339c48ee2c8e3091940a5d3af0625754b099/agentos/workflow_profiles.py), and [agentos/governance_authorization.py](https://github.com/btmerr/agent-os-v1/blob/59a5339c48ee2c8e3091940a5d3af0625754b099/agentos/governance_authorization.py).

Competitive anchors: [Hyperagent scheduled approvals](https://www.hyperagent.com/docs/concepts/agents/invocations/schedules), [Devin security profiles](https://docs.devin.ai/product-guides/security-profiles.md), [Warp workflow](https://docs.warp.dev/factories/how-factories-work/), [Lovable deployment trust evidence](https://docs.lovable.dev/features/trust-center.md), [T3 durable intent](https://raw.githubusercontent.com/pingdotgg/t3code/main/docs/internals/overview.md), and [Kilo finding lifecycle](https://kilo.ai/docs/deploy-secure/security-reviews).

### Claims I would not use

- **“We are the only multi-model or agent-neutral harness.”** Conductor, T3, Warp and others already occupy that space.
- **“Independent review is unique.”** Vorflux explicitly markets review across model labs; Amp can consult another model. Agent OS ordinary lanes retain a fallback; its newly landed high-assurance profile explicitly forbids one.
- **“We uniquely provide audit trails, permissions or security.”** Several competitors have mature administrative and security products. Those feature names do not establish the quality of their guarantees, but they do invalidate the broad uniqueness claim.
- **“Our evidence is independently verifiable today.”** The implementation caps claims at local integrity checking; signatures and external anchors are not present.
- **“Our agents are fully isolated.”** The product's own containment vocabulary does not support that blanket claim.
- **“We produce the most secure code.”** No comparative trial here establishes that outcome. Model quality, tests, review, runtime policy and customer integration all affect it.

An advantage can grow from consistently better execution of shared capabilities: faster setup, clearer decisions, reliable integrations, easier recovery, useful customer-owned evidence, and less review burden. Visual design and copy help people understand and use the controls; they are part of the product, not finishing touches. Sustaining that advantage requires continued delivery and customer learning, not merely a distinctive feature list. Any reusable evaluation data must be collected with customer permission; private code and evidence cannot become a training asset by default.

## 7. Opportunity assessment

This is a qualitative judgment based on feature fit, competition and implementation distance. It is not a market-size study or a numeric opportunity score. The feature matrix answers what products document. It cannot answer which product makes a task easiest, clearest or most dependable. Assess capability coverage and experience quality separately; neither substitutes for the other.

| Possible position | Competitive pressure | Agent OS fit | Assessment |
| --- | --- | --- | --- |
| Clear, dependable workspace for AI-assisted development | Conductor, T3, Amp, Warp, OpenCode and OpenAI. Several free/open options. | Existing surfaces and controls offer a starting point; platform coverage has gaps and comparative usability is untested. | Viable hypothesis if Agent OS makes a complete recurring workflow substantially easier. Shared features are not a disqualifier. |
| Fully autonomous software factory | Warp Factories, Devin, Vorflux and platform-provider agents. | Goals, authority and durable state exist; Program execution and cloud productization lag. | Validate a complete workflow before promising broad unattended delivery. Ease of supervision and recovery could matter as much as autonomy breadth. |
| Vulnerability discovery and remediation | Devin Security Swarm, Kilo Security Agent, Codex Security, Lovable and specialist security vendors. | Verification and protected acceptance are relevant; discovery and finding workflow are missing. | Integrate scanners; avoid competing on discovery breadth first. |
| Native or full-stack app builder | Dactyl, Lovable and Vercel/v0. | Agent OS can govern work; specialized generation, preview, backend and publishing stacks are missing. | Substantial implementation distance today. Integrations can test demand before building a complete application platform. |
| General persistent team assistant | Hyperagent, Notion, Hermes, OpenClaw and ChatGPT Work. | Library, memory and goals provide overlap. | Broad scope with an untested customer need. Prefer the development workflow unless customer evidence supports expansion. |
| Customer-operated acceptance and release evidence for AI-written changes | Overlaps with enterprise controls and CI; fewer directly documented complete matches in this cohort. | Strong alignment with exact authority, private acceptance and causal evidence. | Promising initial segment or product package. Test alongside demand for a simpler complete development experience. |

### Compete on execution quality

The following are design goals and evaluation criteria, not claims that competitors perform poorly or that Agent OS already leads. A familiar capability implemented exceptionally well can be the reason a customer chooses Agent OS.

| Dimension | What better execution would mean | How to evaluate it |
| --- | --- | --- |
| Onboarding and setup | Connect a repository and supported agent, understand the defaults, and reach a useful result without reading internal architecture docs. | Time and help needed from a fresh account to the first verified result; setup abandonment. |
| Workflow and navigation | Move from request to review and delivery in a coherent place; return later without reconstructing the session. | Unassisted completion, navigation errors, repeated context entry, and time to resume. |
| Visual design and information hierarchy | Read status, changes, evidence and the next decision quickly; use readable type, spacing and accessible controls across screen sizes. | Find the next action and explain current status correctly; inspect keyboard, contrast and mobile behavior. |
| Copy and explanations | Understand what happened, what a choice permits, and what to do next in ordinary language. | Comprehension and error rates for setup, approval, blocked work and delivery messages. |
| Trust and approvals | See the actual scope and consequences of an approval, with detail available when needed. Avoid repeated prompts that add no useful decision. | Correct approval decisions, missed risks, interruptions, and active review time. Fewer clicks alone is not success. |
| Reliability and recovery | Preserve work through limits, disconnects and failed checks; give a clear, safe route to resume or repair. | Recovery completion and time, lost work, duplicate effects, and support required. |
| Everyday convenience | Use sensible defaults, consistent commands, useful notifications and continuity between desktop and phone. | Steps and attention needed for repeated tasks; successful handoffs between devices. |
| Result quality and evidence | Deliver the requested result and make its limits easy to inspect and explain. | Accepted outcomes, escaped defects, false blocks, and time to answer a review or audit question. |

Prioritize work by recurring customer friction, the expected improvement in outcome or effort, and implementation cost. Novelty is one input, not an eligibility test. An improved review screen, a clearer error message or a reliable resume action can outrank a new feature. Preserve the underlying controls while making them easier to understand and operate.

### Recommended first customer

Start with engineering owners and small teams already using coding agents who spend too much time setting up work, switching tools, supervising runs, recovering failures or checking whether a result is ready. Test two related buying reasons: a better everyday development workflow, and easier control and evidence for consequential changes. They may support one product, different packages, or different initial customers.

A small B2B supplier or development agency serving security-conscious customers is a concrete segment for the second buying reason. The trigger might be: “Show us how this AI-assisted change was authorized, validated and accepted.” Another customer may buy because the daily workflow is easier and more dependable. Do not require every customer to have an audit problem, or assume governance language alone establishes demand.

### Recommended product promise

> Turn a request into a verified result with less setup and supervision. Stay in control, see what needs your attention, and understand why each change is ready or blocked.

Treat that as a target promise, to prove through customer use. Support it with concrete security controls, customer-held records and integrations with preferred agents. General ingestion of arbitrary third-party agent results, portable signed proof and full team authority still need implementation. The existing wrapped-engine paths provide a starting point, not immediate coverage for every partner.

### One complete customer workflow

1. The customer connects a repository and supported agent, then describes the result they want. The interface proposes clear defaults for scope and checks, explains their consequences, and lets an authorized person approve them.
2. A supported agent works within the authorized environment. If work comes from another harness, Agent OS receives an identified candidate and records what it did and did not observe.
3. Agent OS verifies candidate identity, runs independent configured checks, ingests scanner findings, and obtains the required recorded review/approval.
4. A changed commit, changed policy, revoked approver or altered destination invalidates the relevant proof or authority before the effect.
5. The customer sees the result, unresolved risks and the next decision in a clear review view. A supported delivery integration observes the actual requested endpoint. Failures explain what can be recovered and preserve completed work.
6. A reviewer can inspect and, once delivered, independently verify the package without trusting an agent's narrative or needing the original agent session.

A release check that can be bypassed by direct pushes is not a release boundary. Repository protection and downstream deployment authority must participate. Likewise, an imported third-party transcript cannot prove every tool action occurred; mark imported observations distinctly and re-run the checks needed for acceptance.

The customer should be able to leave and return without deciphering a transcript. Keep advanced evidence available without making everyone read it before taking an ordinary action. The six steps describe a proposed complete experience, not six manual forms or six new approval prompts.

### What to build versus integrate

**Own:** the complete customer experience, including onboarding, task intake, status, review, recovery, copy, navigation, visual design and mobile continuity. Also own the approved outcome/authority contract, candidate and policy binding, protected acceptance, reviewer and human authority rules, exception disposition, causal evidence, safe export, and acceptance/deployment status. Integrating an engine does not require outsourcing the product experience.

**Integrate:** coding engines and existing agent clients where useful, vulnerability scanners, issue systems, Git forges, execution infrastructure, secret providers and application hosting. Reuse the models and tools customers already adopted; hide avoidable integration work behind a consistent interface while explaining meaningful limits.

**Defer:** rebuilding a complete IDE, model gateway business, office document suite, messaging platform, app hosting cloud, native app renderer, or large public skill marketplace before customer need justifies the scope. This is a sequencing choice, not a claim that shared capabilities cannot compete. Build interface features that materially improve the chosen workflow even when competitors already offer them.

### How to test the opportunity

Use the existing commercial plan's design-partner direction: interview prospective customers, recruit a small partner cohort, and seek paid commitments before a broad hosted launch. Run matched pilots around complete workflows, comparing Agent OS with each customer's current agent-plus-CI practice and relevant competitor products. Include routine development tasks as well as approval, audit and recovery scenarios. The next comparison should include observed product use, not just documentation or screenshots.

Measure:

- Accepted outcomes at the requested endpoint, not PR count.
- Seeded authority/proof failures caught, real escaped defects, false blocks and security findings requiring human judgment.
- Actual active reviewer and recovery time; elapsed approval wait is not human labor.
- Time to answer a customer's change-evidence questions and missing-evidence follow-ups.
- Complete provider, infrastructure and support cost per accepted outcome, with unpriced usage shown.
- Fresh-account setup, interrupted-work recovery, backup restoration and the customer's ability to keep/export evidence.
- Unassisted task completion, time to first useful result, and support or documentation required.
- Correct understanding of status, approvals, errors and next actions; effort to resume across sessions and devices.
- Repeated use, stated preference and willingness to pay for the complete experience. Record visual and interaction preferences alongside task outcomes rather than dismissing them as cosmetic.

Keep the same models, tasks and acceptance requirements where practical, and report failures and small-sample uncertainty. A benchmark win on a different task mix does not establish customer value. Do not contact customers, run paid trials or set pricing based on this document alone.

**Continue** if customers repeatedly choose Agent OS and will pay because it makes useful work easier, clearer, more dependable or better controlled. A substantial convenience or design advantage counts, including when the underlying feature is widely available. Stronger acceptance evidence can be one buying reason without being the only one. **Change course** if the chosen customers show no sustained preference or value, avoidable friction outweighs the benefit, or delivery and support costs make the offer unworkable. Positive reactions to a mockup alone do not establish demand; neither does a unique feature nobody uses.

### Commercial shape

A paid customer-operated development workspace is a plausible packaging hypothesis. A focused assurance product or an assurance package within that workspace is another. Choose through observed use and paid demand rather than the number of exclusive features. Keep model and infrastructure charges explicit and separate. Offer implementation/support value where it is required, but measure support burden before making service commitments. Bring-your-own-subscription access is a useful convenience subject to eligibility; the business must also deliver value through the experience and outcomes.

Preserve Brian's current choices: self-hosted first, customer-controlled credentials, passkey-first governance, multiple isolated workspaces, indefinite audit/evidence retention by default, and no required paid identity/compliance vendor in early releases. Archive rather than silently delete workspaces. Qualification and recovery must precede non-owner production invitations. A formal compliance or certification claim would require separate evidence.

## 8. Source conflicts and details that changed the conclusion

- **OpenAI identity versus plan use:** the older identity-only cohort and the 16 DevDay plan-use products are different lists. Lovable is included as an announced competitor, not marked live for plan sharing.
- **Amp permissions:** older news describes a built-in permission-list workflow; current Tools docs say tools run without approval by default and point to policy plugins. Use the current specific documentation rather than merging both into an invented universal guarantee.
- **Amp self-hosting:** hosted-control-plane statements and self-hosted-orb documentation describe different layers. Customer compute is not proof that the Amp server is customer-operated.
- **Pi:** current official docs include MCP configuration and a detailed project-trust model. Older forked README descriptions saying “no MCP” are stale for this review.
- **T3:** the current README supports multiple providers and iOS/Android/web/desktop; older “Codex-only” descriptions are stale. Its transactional intent/receipt architecture is substantive competition for simple durability claims.
- **Kilo:** deployment documentation is marked end of life. Its sandboxing is experimental. The Security Agent's present finding sources and remediation lifecycle are narrower than its future roadmap; do not count planned export/SBOM work as delivered.
- **Hyperagent:** conversational Ask first and scheduled write approval have different documented semantics. The former is behavioral oversight; the latter has separate read-only/previewed-action controls.
- **Devin:** changing a security profile does not automatically update every already-running session. Its exact enforcement timing matters when comparing revocation and dispatch checks.
- **Lovable:** the trust page is generated by the hosting platform for a specific deployment, cannot be edited by app code, and is informational. It is a real counterexample to generic “proof page” differentiation, not a compliance certificate or blocking release gate.
- **Agent OS freshness update:** high assurance now binds its profile to approval, requires protected acceptance and different-provider review, forces scoped egress, and disallows remote execution and automatic merge in version 1. Ordinary lanes retain their existing fallback behavior. Governance contract/evaluator and audit/checkpoint foundations have also landed; full login, approval consumption, persistence, signing and cutover remain unfinished. Evidence exports still claim only local integrity.

No finding in this report changes production policy, enables a provider integration, launches a trial, or adds backlog tasks. The defined competitor register and feature comparison are durable research inputs for those later decisions.

## Primary references

All source IDs used in the comparison resolve below. Full retrieval metadata is in the source registry.

| Source ID | Primary page |
| --- | --- |
| OA-directory | [https://learn.chatgpt.com/docs/sign-in-with-chatgpt.md](https://learn.chatgpt.com/docs/sign-in-with-chatgpt.md) |
| OA-limits | [https://developers.openai.com/siwc/token-sharing-open-source/preview-limitations.md](https://developers.openai.com/siwc/token-sharing-open-source/preview-limitations.md) |
| OA-plan-help | [https://help.openai.com/en/articles/20001542-using-your-chatgpt-plan-in-other-apps-and-sites](https://help.openai.com/en/articles/20001542-using-your-chatgpt-plan-in-other-apps-and-sites) |
| OA-quickstart | [https://developers.openai.com/siwc/quickstart.md](https://developers.openai.com/siwc/quickstart.md) |
| OA-recap | [https://openai.com/index/devday-2026-recap/](https://openai.com/index/devday-2026-recap/) |
| OA-security | [https://learn.chatgpt.com/docs/security/setup.md](https://learn.chatgpt.com/docs/security/setup.md) |
| amp-models | [https://ampcode.com/docs/models-and-subagents](https://ampcode.com/docs/models-and-subagents) |
| amp-orbs | [https://ampcode.com/docs/orbs](https://ampcode.com/docs/orbs) |
| amp-pricing | [https://ampcode.com/docs/pricing](https://ampcode.com/docs/pricing) |
| amp-remote | [https://ampcode.com/docs/cli/remote-control](https://ampcode.com/docs/cli/remote-control) |
| amp-security | [https://ampcode.com/security](https://ampcode.com/security) |
| amp-shipping | [https://ampcode.com/docs/orbs/shipping](https://ampcode.com/docs/orbs/shipping) |
| amp-tools | [https://ampcode.com/docs/tools](https://ampcode.com/docs/tools) |
| amp-workspaces | [https://ampcode.com/docs/collaborate/workspaces](https://ampcode.com/docs/collaborate/workspaces) |
| conductor-harness | [https://www.conductor.build/docs/reference/harnesses](https://www.conductor.build/docs/reference/harnesses) |
| conductor-security | [https://www.conductor.build/docs/reference/security-and-permissions](https://www.conductor.build/docs/reference/security-and-permissions) |
| conductor-workflow | [https://www.conductor.build/docs/concepts/workflow](https://www.conductor.build/docs/concepts/workflow) |
| dactyl-architecture | [https://dactyl.dev/blog/how-dactyl-works/](https://dactyl.dev/blog/how-dactyl-works/) |
| dactyl-home | [https://dactyl.dev/](https://dactyl.dev/) |
| dactyl-workspace | [https://dactyl.dev/docs/workspace/](https://dactyl.dev/docs/workspace/) |
| devin-admin-security | [https://docs.devin.ai/admin/security.md](https://docs.devin.ai/admin/security.md) |
| devin-capabilities | [https://docs.devin.ai/work-with-devin/advanced-capabilities.md](https://docs.devin.ai/work-with-devin/advanced-capabilities.md) |
| devin-deepwiki | [https://docs.devin.ai/work-with-devin/deepwiki.md](https://docs.devin.ai/work-with-devin/deepwiki.md) |
| devin-index | [https://docs.devin.ai/llms.txt](https://docs.devin.ai/llms.txt) |
| devin-outposts | [https://docs.devin.ai/cloud/outposts/overview.md](https://docs.devin.ai/cloud/outposts/overview.md) |
| devin-profiles | [https://docs.devin.ai/product-guides/security-profiles.md](https://docs.devin.ai/product-guides/security-profiles.md) |
| devin-swarm | [https://docs.devin.ai/work-with-devin/security-swarm.md](https://docs.devin.ai/work-with-devin/security-swarm.md) |
| hermes-features | [https://hermes-agent.nousresearch.com/docs/user-guide/features/overview/](https://hermes-agent.nousresearch.com/docs/user-guide/features/overview/) |
| hermes-overview | [https://hermes-agent.nousresearch.com/docs/](https://hermes-agent.nousresearch.com/docs/) |
| hermes-security | [https://hermes-agent.nousresearch.com/docs/user-guide/security](https://hermes-agent.nousresearch.com/docs/user-guide/security) |
| hermes-skills | [https://hermes-agent.nousresearch.com/docs/user-guide/features/skills](https://hermes-agent.nousresearch.com/docs/user-guide/features/skills) |
| hyperagent-browser | [https://www.hyperagent.com/docs/tools/browser](https://www.hyperagent.com/docs/tools/browser) |
| hyperagent-config | [https://www.hyperagent.com/docs/concepts/agents/configuration](https://www.hyperagent.com/docs/concepts/agents/configuration) |
| hyperagent-delegation | [https://www.hyperagent.com/docs/concepts/agents/invocations/other-agents](https://www.hyperagent.com/docs/concepts/agents/invocations/other-agents) |
| hyperagent-overview | [https://www.hyperagent.com/docs/concepts/how-hyperagent-fits-together](https://www.hyperagent.com/docs/concepts/how-hyperagent-fits-together) |
| hyperagent-schedules | [https://www.hyperagent.com/docs/concepts/agents/invocations/schedules](https://www.hyperagent.com/docs/concepts/agents/invocations/schedules) |
| hyperagent-tools | [https://www.hyperagent.com/docs/tools](https://www.hyperagent.com/docs/tools) |
| hyperagent-workspaces | [https://www.hyperagent.com/docs/concepts/teams/team-agents](https://www.hyperagent.com/docs/concepts/teams/team-agents) |
| kilo-automate | [https://kilo.ai/docs/automate](https://kilo.ai/docs/automate) |
| kilo-code | [https://kilo.ai/docs/code-with-ai](https://kilo.ai/docs/code-with-ai) |
| kilo-deploy-retired | [https://kilo.ai/docs/deploy-secure](https://kilo.ai/docs/deploy-secure) |
| kilo-enterprise | [https://kilo.ai/enterprise](https://kilo.ai/enterprise) |
| kilo-index | [https://kilo.ai/docs](https://kilo.ai/docs) |
| kilo-security | [https://kilo.ai/docs/deploy-secure/security-reviews](https://kilo.ai/docs/deploy-secure/security-reviews) |
| lovable-cloud | [https://docs.lovable.dev/features/cloud.md](https://docs.lovable.dev/features/cloud.md) |
| lovable-enterprise | [https://docs.lovable.dev/introduction/lovable-for-enterprise.md](https://docs.lovable.dev/introduction/lovable-for-enterprise.md) |
| lovable-forges | [https://docs.lovable.dev/integrations/git-sync-overview.md](https://docs.lovable.dev/integrations/git-sync-overview.md) |
| lovable-git | [https://docs.lovable.dev/integrations/github.md](https://docs.lovable.dev/integrations/github.md) |
| lovable-overview | [https://docs.lovable.dev/introduction/welcome.md](https://docs.lovable.dev/introduction/welcome.md) |
| lovable-plan | [https://docs.lovable.dev/features/plan-mode.md](https://docs.lovable.dev/features/plan-mode.md) |
| lovable-security | [https://docs.lovable.dev/features/security.md](https://docs.lovable.dev/features/security.md) |
| lovable-testing | [https://docs.lovable.dev/features/testing.md](https://docs.lovable.dev/features/testing.md) |
| lovable-trust | [https://docs.lovable.dev/features/trust-center.md](https://docs.lovable.dev/features/trust-center.md) |
| notion-agents | [https://www.notion.com/help/custom-agents](https://www.notion.com/help/custom-agents) |
| notion-ai | [https://www.notion.com/help/notion-ai-faqs](https://www.notion.com/help/notion-ai-faqs) |
| notion-security | [https://www.notion.com/help/custom-agents-security-features](https://www.notion.com/help/custom-agents-security-features) |
| openclaw-features | [https://docs.openclaw.ai/concepts/features](https://docs.openclaw.ai/concepts/features) |
| openclaw-permissions | [https://docs.openclaw.ai/gateway/security/tool-permissions](https://docs.openclaw.ai/gateway/security/tool-permissions) |
| openclaw-readme | [https://raw.githubusercontent.com/openclaw/openclaw/main/README.md](https://raw.githubusercontent.com/openclaw/openclaw/main/README.md) |
| openclaw-sandbox | [https://docs.openclaw.ai/gateway/sandboxing](https://docs.openclaw.ai/gateway/sandboxing) |
| openclaw-security | [https://docs.openclaw.ai/gateway/security](https://docs.openclaw.ai/gateway/security) |
| opencode-acp | [https://opencode.ai/docs/acp/](https://opencode.ai/docs/acp/) |
| opencode-agents | [https://opencode.ai/docs/agents/](https://opencode.ai/docs/agents/) |
| opencode-github | [https://opencode.ai/docs/github/](https://opencode.ai/docs/github/) |
| opencode-index | [https://opencode.ai/docs/](https://opencode.ai/docs/) |
| opencode-lsp | [https://opencode.ai/docs/lsp/](https://opencode.ai/docs/lsp/) |
| opencode-permissions | [https://opencode.ai/docs/permissions/](https://opencode.ai/docs/permissions/) |
| pi-extensions | [https://raw.githubusercontent.com/earendil-works/pi/main/packages/coding-agent/docs/extensions.md](https://raw.githubusercontent.com/earendil-works/pi/main/packages/coding-agent/docs/extensions.md) |
| pi-index | [https://raw.githubusercontent.com/earendil-works/pi/main/packages/coding-agent/docs/index.md](https://raw.githubusercontent.com/earendil-works/pi/main/packages/coding-agent/docs/index.md) |
| pi-models | [https://raw.githubusercontent.com/earendil-works/pi/main/packages/coding-agent/docs/models.md](https://raw.githubusercontent.com/earendil-works/pi/main/packages/coding-agent/docs/models.md) |
| pi-readme | [https://raw.githubusercontent.com/earendil-works/pi/main/packages/coding-agent/README.md](https://raw.githubusercontent.com/earendil-works/pi/main/packages/coding-agent/README.md) |
| pi-security | [https://raw.githubusercontent.com/earendil-works/pi/main/packages/coding-agent/docs/security.md](https://raw.githubusercontent.com/earendil-works/pi/main/packages/coding-agent/docs/security.md) |
| pi-sessions | [https://raw.githubusercontent.com/earendil-works/pi/main/packages/coding-agent/docs/sessions.md](https://raw.githubusercontent.com/earendil-works/pi/main/packages/coding-agent/docs/sessions.md) |
| t3-git | [https://raw.githubusercontent.com/pingdotgg/t3code/main/docs/user/source-control.md](https://raw.githubusercontent.com/pingdotgg/t3code/main/docs/user/source-control.md) |
| t3-guide | [https://t3.codes/](https://t3.codes/) |
| t3-internals | [https://raw.githubusercontent.com/pingdotgg/t3code/main/docs/internals/overview.md](https://raw.githubusercontent.com/pingdotgg/t3code/main/docs/internals/overview.md) |
| t3-permissions | [https://raw.githubusercontent.com/pingdotgg/t3code/main/docs/user/permission-modes.md](https://raw.githubusercontent.com/pingdotgg/t3code/main/docs/user/permission-modes.md) |
| t3-readme | [https://raw.githubusercontent.com/pingdotgg/t3code/main/README.md](https://raw.githubusercontent.com/pingdotgg/t3code/main/README.md) |
| t3-remote | [https://raw.githubusercontent.com/pingdotgg/t3code/main/docs/user/remote-access.md](https://raw.githubusercontent.com/pingdotgg/t3code/main/docs/user/remote-access.md) |
| v0-agent | [https://v0.app/docs/agentic-features](https://v0.app/docs/agentic-features) |
| v0-chatgpt | [https://v0.app/docs/chatgpt](https://v0.app/docs/chatgpt) |
| v0-enterprise | [https://v0.app/docs/enterprise](https://v0.app/docs/enterprise) |
| v0-index | [https://v0.app/docs](https://v0.app/docs) |
| v0-security | [https://v0.app/docs/security](https://v0.app/docs/security) |
| vercel-gateway | [https://vercel.com/docs/ai-gateway](https://vercel.com/docs/ai-gateway) |
| vercel-sandbox | [https://vercel.com/docs/vercel-sandbox](https://vercel.com/docs/vercel-sandbox) |
| vercel-workflow | [https://vercel.com/docs/workflow](https://vercel.com/docs/workflow) |
| vorflux-manifesto | [https://vorflux.com/manifesto](https://vorflux.com/manifesto) |
| vorflux-privacy | [https://vorflux.com/privacy-policy/](https://vorflux.com/privacy-policy/) |
| vorflux-terms | [https://vorflux.com/terms-of-service/](https://vorflux.com/terms-of-service/) |
| warp-automation | [https://docs.warp.dev/_llms-txt/automation-platform.txt](https://docs.warp.dev/_llms-txt/automation-platform.txt) |
| warp-enterprise | [https://docs.warp.dev/enterprise](https://docs.warp.dev/enterprise) |
| warp-factory | [https://docs.warp.dev/factories/](https://docs.warp.dev/factories/) |
| warp-factory-bench | [https://docs.warp.dev/factories/benchmarks/](https://docs.warp.dev/factories/benchmarks/) |
| warp-factory-flow | [https://docs.warp.dev/factories/how-factories-work/](https://docs.warp.dev/factories/how-factories-work/) |
| warp-factory-learn | [https://docs.warp.dev/factories/measure-and-improve/self-improvement/](https://docs.warp.dev/factories/measure-and-improve/self-improvement/) |
| warp-factory-security | [https://docs.warp.dev/factories/infrastructure-and-security/](https://docs.warp.dev/factories/infrastructure-and-security/) |
| warp-harnesses | [https://docs.warp.dev/platform/harnesses/](https://docs.warp.dev/platform/harnesses/) |
| warp-security | [https://docs.warp.dev/enterprise/security-and-compliance/security-overview](https://docs.warp.dev/enterprise/security-and-compliance/security-overview) |
