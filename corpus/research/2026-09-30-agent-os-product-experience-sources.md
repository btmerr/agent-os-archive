---
title: Agent OS product experience research sources and evidence limits
source: primary references listed below and direct repository observation
fetched: 2026-09-30
topics: sources, research-method, product, design, competitors, commercial
kind: research
corpus_status: historical
applies: planning
---

# Source register and research method

> Historical record, 2026-11-04. This is a point-in-time study. Its re-check date passed without a re-check, so read it as what was true when it was written.

## Scope and method

Research date: **30 September 2026**. All entries below were accessed during this conversation, including the initial planning investigation. “Living” means no stable publication date was established; access date is not publication date. Existing Agent OS research is listed separately and is not counted as freshly re-read external evidence.

The study combined primary-source web research, focused code inspection, same-day repository research reconciliation, a read-only live web audit, and explicit commercial/design reasoning. The initial broad searches covered product documentation, engineering articles, design practice, customer friction, measurement, pricing, naming, and acquisition cases. Focused follow-ups resolved contradictions that could change a recommendation.

The public friction sample included vendor forums, GitHub issues, Hacker News, and search-discovered Reddit discussions. The final friction claims rely on directly opened threads and primary engineering accounts. This was a purposive qualitative sample, not a scraped or representative complaint corpus. No frequency percentages are inferred from it. X, private Slack, support/CRM systems, and interviews were not accessed. No outreach occurred.

Evidence labels used in the reports:

- **Observed:** directly inspected runtime behavior or a current repository fact.
- **Documented:** a vendor, standard, or research source explicitly states it; not independently validated performance.
- **Historical:** a dated observation or study that may no longer describe the product.
- **Inference:** reasoning from evidence, including audience selection and strategic implications.
- **Proposed:** a future product behavior, price, test threshold, or delivery estimate.
- **Unknown:** evidence was not available or does not establish the claim.

“Complete research” means coverage of all accepted decision areas, not a claim to have read every document on the internet or measured unobserved customers. The stopping rule was decision coverage plus targeted checks of the strongest counterexamples. Customer demand, repeat use, and comparative performance remain experiments, as the accepted plan allowed.

## Product craft, interaction, and standards

| ID | Source | Publication / version | What it contributes; evidence limit |
| --- | --- | --- | --- |
| R01 | [Stripe API design history](https://stripe.com/blog/payment-api-design) | 2020-12-15 | Initial framing on conceptual consistency and real integration examples. Search extraction was richer than the redirected article body; not used for a detailed historical causal claim. |
| R02 | [Stripe idempotency](https://stripe.com/blog/idempotency) | Historical engineering article | Predictable retry/recovery as API design. Does not establish Agent OS guarantees. |
| R03 | [Stripe Workbench overview](https://docs.stripe.com/workbench/overview) | Living | Objects, request logs, events, inspection, and API exploration. Vendor documentation, not an authenticated account trial. |
| R04 | [Stripe Workbench entry](https://docs.stripe.com/workbench) | Living | Direct browser capture of navigation, task links, and machine-readable documentation access. |
| R05 | [Stripe testing](https://docs.stripe.com/testing) | Living | Safe test scenarios and explicit test context; inspiration for a disposable first-result experience. |
| R06 | [Linear interface refresh](https://linear.app/now/behind-the-latest-design-refresh) | 2026-03-12 | Attention hierarchy, consistent controls, agent-assisted design iteration. Screenshot is the vendor's published comparison. |
| R07 | [Linear on quality](https://linear.app/now/why-is-quality-so-rare) | 2025-05-27 | Founder account of craft as a business strategy. Not causal proof that the same strategy succeeds for Agent OS. |
| R08 | [Linear: build with users](https://linear.app/method/build-with-users) | Living | Balance product judgment with concrete user problems. Method guidance rather than market evidence. |
| R09 | [Raycast extension architecture](https://www.raycast.com/blog/how-raycast-api-extensions-work) | 2023-05-31 | Consistent platform interaction for extensions. Historical architecture account; no current native performance benchmark. |
| R10 | [Apple Human Interface Guidelines](https://developer.apple.com/design/human-interface-guidelines/) | Living | Native reference target. Writing-page extraction was limited to a JavaScript shell; no detailed current API claim relies on it. |
| R11 | [WCAG 2.2](https://www.w3.org/TR/WCAG22/) | W3C Recommendation | Accessibility acceptance reference. This research is not a conformance audit. |
| R12 | [Command Line Interface Guidelines](https://clig.dev/) | Living | Human-readable and scriptable CLI behavior. The guide explicitly does not cover full-screen TUI design comprehensively. |
| R13 | [Human–AI interaction guidelines](https://www.microsoft.com/en-us/research/project/guidelines-for-human-ai-interaction/) | 2019 research | Expectation setting, control, correction, and behavior over time. General design evidence, not a product-specific usability result. |
| R14 | [Google HEART](https://research.google/pubs/measuring-the-user-experience-on-a-large-scale-user-centered-metrics-for-web-applications/) | 2010 research | Goals, signals, and user-centered measurements. Does not supply the proposed pilot thresholds. |
| R15 | [Diátaxis introduction](https://www.diataxis.fr/start-here/) | Living | Separate tutorial, how-to, reference, and explanation needs without duplicating a product model. |
| R16 | [GOV.UK error summary](https://design-system.service.gov.uk/components/error-summary/) | Living | Actionable form errors and navigation to affected controls. Not an agent-specific safety contract. |
| R17 | [Web Vitals](https://web.dev/articles/vitals) | Living | Field performance target definitions. No Agent OS field-performance measurements were collected. |
| R18 | [SVPG product risks](https://www.svpg.com/four-big-risks/) | Method article | Distinguish value, usability, feasibility, and viability. The framework is not evidence of demand. |
| R19 | [GOV.UK: solve a whole problem](https://www.gov.uk/service-manual/service-standard/point-2-solve-a-whole-problem) | Living | Check that setup, completion, recovery, and support belong to the product outcome. |

## Agent engineering and platform contracts

| ID | Source | Publication / version | What it contributes; evidence limit |
| --- | --- | --- | --- |
| R20 | [Anthropic: long-running app harnesses](https://www.anthropic.com/engineering/harness-design-long-running-apps) | 2026-03-24 | Separating generation/evaluation, design criteria, and long-task handling. Vendor experiment, not proof of arbitrary autonomous product quality. |
| R21 | [Anthropic: effective long-running harnesses](https://www.anthropic.com/engineering/effective-harnesses-for-long-running-agents) | 2025-11-26 | Persistent progress and structured handoff as engineering methods. Revalidate against current models rather than copying fixed complexity. |
| R22 | [Anthropic: tools for agents](https://www.anthropic.com/engineering/writing-tools-for-agents) | 2025-09-11 | Clear tool scope, efficient results, and task evaluations. Adapter authority remains governed by Agent OS contracts. |
| R23 | [Claude Code auto mode](https://www.anthropic.com/engineering/claude-code-auto-mode) | 2026-03-25 | Vendor account of permission fatigue and automation tradeoffs. Does not justify removing Agent OS authority checks. |
| R24 | [Anthropic Managed Agents](https://www.anthropic.com/engineering/managed-agents) | 2026-04-08 | Provider expansion into session, harness, and execution infrastructure. Architectural documentation rather than an adoption benchmark. |
| R25 | [OpenAI / ChatGPT features](https://learn.chatgpt.com/docs/features) | Living | Current general-work and coding-adjacent feature map. Old Codex features URL redirects here; Markdown body was also read. |
| R26 | [Sign in with ChatGPT directory](https://learn.chatgpt.com/docs/sign-in-with-chatgpt) | Living; checked 2026-09-30 | Distinguishes plan-use partners, sign-in-only apps, open-source integrations, and coming-soon entries. |
| R27 | [OpenAI integration quickstart](https://developers.openai.com/siwc/quickstart) | Living | Separate identity/inference scopes and commercial eligibility. No Agent OS program approval is inferred. |
| R28 | [MCP tools](https://modelcontextprotocol.io/specification/2025-11-25/server/tools) | Stable dated revision 2025-11-25 | Schemas, results, tool errors, and interaction considerations. Draft material is not silently treated as this version. |
| R29 | [MCP Apps overview](https://apps.extensions.modelcontextprotocol.io/api/documents/overview.html) | Living extension docs | Rich UI as an optional client capability; text/structured fallback remains necessary. |
| R30 | [LangGraph overview](https://docs.langchain.com/oss/python/langgraph/overview) | Living | Framework-level orchestration and human-in-the-loop capabilities. Not a finished consumer workflow. |
| R31 | [LangGraph persistence](https://docs.langchain.com/oss/python/langgraph/persistence) | Living; durable-execution URL redirected | Persistence/checkpoint concepts. Does not establish complete recording or universal replay for Agent OS. |

## Competitors and pricing

| ID | Source | Publication / version | What it contributes; evidence limit |
| --- | --- | --- | --- |
| R32 | [Cursor Automations](https://cursor.com/docs/cloud-agent/automations) | Living | Triggered cloud-agent work and integrations. No automation was run. |
| R33 | [Cursor pricing](https://cursor.com/pricing) | Living; checked 2026-09-30 | Inspected monthly entry prices and team packaging. Usage, promotions, taxes, and plan changes require a fresh quote. |
| R34 | [GitHub Agent HQ](https://github.blog/news-insights/company-news/welcome-home-agents/) | 2025 announcement | Cross-surface/agent direction and incumbent distribution. Preserve future-tense announcement qualifications. |
| R35 | [Conductor workflow](https://www.conductor.build/docs/concepts/workflow) | Living | Workspace, review, checks, PR, merge, and archive journey. Documentary comparison only. |
| R36 | [Conductor pricing](https://www.conductor.build/pricing) | Living; checked 2026-09-30 | Free local tier, Pro $50/month, Teams $60/user/month. Corrects an overbroad “free” competitive assumption. |
| R37 | [Vibe Kanban docs](https://www.vibekanban.com/docs) | Living | Plan/review workflow, workspaces, remote access, and integrations. No hands-on competitor trial. |
| R38 | [OpenCode TUI](https://opencode.ai/docs/tui/) | Living | Terminal discovery, sessions, editor handoff, and control patterns. No running OpenCode session was inspected. |
| R39 | [OpenCode permissions](https://opencode.ai/docs/permissions/) | Living | Configurable permissions and auto behavior. Different semantics from approval-bound Agent OS policy. |
| R40 | [T3 README](https://raw.githubusercontent.com/pingdotgg/t3code/main/README.md) | Moving main; checked 2026-09-30 | Current multi-provider/mobile/web/desktop positioning. Not an independent platform qualification. |
| R41 | [Devin security profiles](https://docs.devin.ai/product-guides/security-profiles) | Living | Profile controls and session-level behavior. No security testing or superiority claim. |
| R42 | [Warp Factories workflow](https://docs.warp.dev/factories/how-factories-work/) | Updated 2026-09-24; Early Access | Stages, retained work identity, advisory review, human handoff, and control boundaries. |
| R43 | [OpenHands SDK](https://www.openhands.dev/product/sdk) | Living | Programmatic customization and workflow alternative. Marketing comparison claims were not adopted as facts about competitors. |
| R44 | [OpenHands pricing](https://www.openhands.dev/pricing) | Living | Local, cloud, self-hosted/enterprise packaging. Free software access does not mean free inference or compute. |
| R45 | [Hyperagent concepts](https://www.hyperagent.com/docs/concepts/how-hyperagent-fits-together) | Living | Persistent general-work model and reusable context. Does not prove customer demand for an Agent OS expansion. |
| R46 | [Notion Custom Agents](https://www.notion.com/help/custom-agents) | Living | Agents inside an existing collaborative workspace and triggered work. No workspace data was accessed. |

## User friction and outcome research

| ID | Source | Publication / version | What it contributes; evidence limit |
| --- | --- | --- | --- |
| R47 | [Stack Overflow AI survey](https://survey.stackoverflow.co/2025/ai) | 2025 survey | Adoption/trust context. Self-selection, age, and question-specific denominators limit generalization. |
| R48 | [METR experiment update](https://metr.org/blog/2026-02-24-uplift-update/) | 2026-02-24 | Why selection, changed task mix, and concurrent agent work complicate speed claims. |
| R49 | [DORA 2025](https://dora.dev/research/2025/dora-report/) | 2025 report landing/summary | AI outcomes depend on the surrounding work system. No uninspected PDF statistic is used. |
| R50 | [Cursor cloud pricing discussion](https://forum.cursor.com/t/what-is-the-pricing-structure-for-using-cloud-agents/156843) | April–September 2026 thread | First-hand cost confusion and corrected staff guidance. The initial incorrect reply is not current pricing authority. |
| R51 | [Vibe Kanban issue #880](https://github.com/BloopAI/vibe-kanban/issues/880) | Opened 2025-09-27; closed | Historical report of work loss after a crash. No claim that the defect persists. |
| R52 | [Claude Code issue #57118](https://github.com/anthropics/claude-code/issues/57118) | May 2026 report; closed as not planned; duplicate/stale labels | Detailed reported interruption burden. User allegations and costs were not independently reproduced or adopted as incidence estimates. |
| R53 | [HN: rhythm of agentic coding](https://news.ycombinator.com/item?id=47356614) | Discussion; date not independently resolved | Contrasting qualitative experiences with waiting, interruption, and batching. Not representative sampling. |

## Naming and acquisition cases

| ID | Source | Publication / version | What it contributes; evidence limit |
| --- | --- | --- | --- |
| R54 | [Agno AgentOS](https://docs.agno.com/agent-os/introduction) | Living | Direct evidence of adjacent name usage. Not a trademark opinion. |
| R55 | [Builder Methods Agent OS](https://buildermethods.com/agent-os/concepts) | Living | Another exact public product name in agent-assisted development. Not a legal clearance search. |
| R56 | [Cognition / Windsurf](https://cognition.com/blog/windsurf) | 2025-07-14 | Announced transaction assets and reported commercial traction. Historical seller/buyer statements, not audited valuation evidence. |
| R57 | [Vercel / Turborepo](https://vercel.com/blog/vercel-acquires-turborepo) | 2021-12-09 | Technical capability and founder fit with a platform strategy. Vendor speed claims are not used as Agent OS benchmarks. |
| R58 | [Figma / Payload team](https://www.figma.com/blog/payload-joins-figma/) | 2025-06-17 | Design-to-production expansion, community, and developer-product fit. Keep the announcement's team-joining wording. |
| R59 | [Stripe / Lemon Squeezy](https://www.lemonsqueezy.com/blog/stripe-acquires-lemon-squeezy) | 2024-07-26 | Seller's account of a complete commerce workflow joining Stripe. One direct fetch returned 403; the article body was read through web retrieval. |

## Internal evidence and prior work

| ID | Source | Use and limit |
| --- | --- | --- |
| I01 | [Current positioning](../../docs/POSITIONING.md) and [current-main version](https://github.com/btmerr/agent-os-v1/blob/01095159e1150d6062741cb3b5e6e4d2e4cee329/docs/POSITIONING.md) | Existing promise and bounded claims; not customer-facing copy approval for this proposal |
| I02 | [Design system](../../docs/design/DESIGN_SYSTEM.md) | Work / Builds / Library authority and retired directions; not proof of runtime parity |
| I03 | [September 14 trials](../notes/2026-09-14-harness-value-trials.md) | Small historical comparison including failures, latency, and mergeability; not rerun |
| I04 | [Commercial roadmap](2026-08-12-commercial-release-roadmap.md) | Existing customer-control, onboarding, and provider constraints; plan status is not implementation status |
| I05 | [Release productization](../plans/future-ideas/01-release-productization.md) | Dormant installation/release proposal; no queue activation |
| I06 | [Hosted commercial foundation](../plans/future-ideas/04-hosted-commercial-foundation.md) | Dormant commercial scope; no new hosted architecture authority |
| I07 | [Same-day competitor review](https://github.com/btmerr/agent-os-v1/blob/01095159e1150d6062741cb3b5e6e4d2e4cee329/corpus/research/2026-09-30-harness-competitive-review.md) | Prior 16-product/144-row review with 99 cited primary references. Incorporated selectively; those 99 are not counted as fresh reads here. |
| I08 | [Same-day feature catalog](https://github.com/btmerr/agent-os-v1/blob/01095159e1150d6062741cb3b5e6e4d2e4cee329/corpus/research/2026-09-30-agent-os-commercial-feature-catalog.md) | Broader current capability classification; proposed features remain unimplemented |
| I09 | [Live audit](2026-09-30-agent-os-product-experience-audit.md) and [image manifest](2026-09-30-agent-os-product-experience-assets/manifest.json) | Six current product captures and two reference captures; no generated UI or edited screenshots |
| I10 | [API contract](../../docs/AGENT_API.md), [MCP contract](../../docs/MCP.md), [MCP code](../../agentos/mcp.py), [TUI code](../../agentos/tui.py) | Cross-surface semantics and static descriptor inspection; no live mutating API trial |
| I11 | [Native root](../../apps/ios/AgentOS/App/RootTabView.swift) and [native README](../../apps/ios/README.md) | Source-backed iOS presence; README and current tab implementation differ in migration description |
| I12 | [Invariants](../../docs/INVARIANTS.md) and [current-main high-assurance profile](https://github.com/btmerr/agent-os-v1/blob/01095159e1150d6062741cb3b5e6e4d2e4cee329/agentos/workflow_profiles.py) | Limits the permissible product claims; no new security assessment |
| I13 | [Conversation-workspace study](../../docs/design/conversation-workspace/README.md) | Added during independent review: newer visual proposal not automatically reconciled with the formal design authority; existing C02/C03 point to it |
| I14 | [Independent review and backlog reconciliation](../reviews/2026-09-30-agent-os-product-experience-review.md) | Two agents' findings, applied corrections and live graph receipt; review is not customer validation |

The shared historical memory indexes were used to locate prior decisions. Current code, repository contracts, and direct observations took precedence. No historical live-state claim was carried forward without qualification or verification.

## Contradictions that changed the analysis

1. **Entry route versus deployment:** the root cockpit and consumer Work interface came from the same commit. The observed difference is routing/product presentation, not evidence of a stale service.
2. **Native migration language:** the iOS README describes a transitional operator client; current root code has Work/Builds/Library tabs. The report credits the source implementation without claiming fresh device proof.
3. **Free Conductor:** current pricing has paid cloud/team tiers. Free local access remains, but “the whole product is free” is no longer an adequate comparison.
4. **Cursor billing:** the opened support thread corrects its own initial answer. Current pricing documentation outranks the old answer; the thread supports a clarity problem, not a definitive billing rule.
5. **AI productivity:** the old METR slowdown finding cannot be used as a current general result. The 2026 update explicitly describes selection and measurement problems.
6. **Agent-neutral uniqueness:** multiple products document provider choice and cross-surface work. Agent OS can win on execution quality without claiming exclusivity.
7. **MCP support versus product parity:** a working transport and many tools do not establish that an agent can use the same Work/Build journey as a web user.
8. **Governance foundation versus finished identity:** newly landed contracts and evaluators are credited at their actual scope. They are not a complete customer login or recovery product.
9. **Approval simplicity versus weakened authority:** unnecessary navigation confirmations should go away; consequential authority checks should not. The report separates them.
10. **Visual-reference omission found by review:** the original report preferred the formal editorial/indigo baseline without incorporating the newer conversation-workspace proposal and C02/C03 queue direction. The revised specification removes that preference and requires evidence-based reconciliation before shipping.
11. **Customer selection and pilot sequencing:** requiring multiple agent tools favored the proposed product; the cohort now includes single-agent teams. The revised roadmap separates pilot preparation from new native clients and broad hosted completion.

## Confidence and remaining experiments

High confidence: the current UI observations, current documented competitor capabilities at their stated scope, naming crowding, and the existence of cross-surface semantic gaps in inspected code.

Moderate confidence: a coherent result/recovery experience is a plausible source of value; a founder can use agents to improve iteration speed while retaining design judgment; customer-operated packaging fits existing constraints.

Low confidence until measured: the exact initial customer, prices, support costs, conversion, retention, supervision savings, platform demand, and acquisition interest. These uncertainties are not resolved by more desk research. The delivery document specifies the next tests.

## Research coverage check

| Accepted area | Completed output | Explicit remaining limit |
| --- | --- | --- |
| Current Agent OS | Live audit, code map, deployment identity, historical trial review | No production fault injection or full native/device qualification |
| Customers | Segment comparison and selected hypothesis | Interviews and payment tests not performed |
| Competitors | Fresh workflow/price checks plus incorporated broad cohort | No authenticated comparative product trials |
| Stripe/product references | Patterns translated into requirements, two captured references | No assertion that copying them ensures growth |
| Information architecture | Proposed model, journey, and migration constraints | Comprehension tests remain proposed |
| All interfaces | Web/native/API/TUI/MCP contract and capability matrix | New interfaces are specifications, not delivered software |
| Brand/copy/craft | Naming recommendation, visual principles, concrete copy, docs structure | No legal clearance or approved new identity |
| Agent production | Bounded design/build/evaluation loop and founder role | No new autonomous design benchmark |
| Economics/acquisition | Cost model, offers to test, case analysis, strategic assets | No forecast, buyer interest, or published price |
| Roadmap/validation | Sequenced outcomes, effort ranges, tests, continue/change rules | Not queued or launched by the research |

## Verification record

Research-specific checks cover relative links, image hashes, source IDs, arithmetic, Markdown rendering, and responsive report navigation. Results are recorded in the [verification record](2026-09-30-agent-os-product-experience-assets/verification.json). These checks establish that the research package is internally usable; they do not validate its customer or commercial hypotheses.
