---
title: Agent OS commercial experiments and product delivery program
source: repo synthesis with primary references linked inline
fetched: 2026-09-30
topics: revenue, pricing, distribution, acquisition, roadmap, validation, agentic-design
kind: research
corpus_status: historical
applies: planning
---

# Earn revenue while building strategic value

> Historical record, 2026-11-04. This is a point-in-time study. Its re-check date passed without a re-check, so read it as what was true when it was written.

This document implements the business and delivery analysis in the accepted research plan. Prices, targets, effort ranges, and dates below are **proposed experiments and planning assumptions**. They are not published offers, forecasts, commitments, or demonstrated results. No customer was contacted and no paid trial was started.

## Commercial shape

Recommend a **paid, customer-operated software workspace with optional fixed-scope onboarding**. Charge for making agent work coherent, reviewable, recoverable, and easy to direct. Keep model and infrastructure charges explicit. Preserve customer-controlled credentials, self-hosted authority, multiple isolated workspaces, passkey-first direction, and indefinite audit/evidence retention by default. No paid identity/compliance provider becomes mandatory in early releases.

| Model | Why it might work | Main cost/risk | Recommendation |
| --- | --- | --- | --- |
| Customer-operated subscription | Fits present control and privacy direction; limits vendor compute exposure | Installation, updates, and support are still real costs | First packaging hypothesis |
| Hosted subscription with customer-operated runners | Easier web access; local credentials and platform work can remain local | Identity, tenancy, connections, durable state, and outages become vendor obligations | Later option after reliable pilots and explicit architectural approval |
| Fully managed execution with bundled inference | Simple invoice and onboarding | Variable task cost, abuse, retries, quota, and support can destroy margin | Do not offer unlimited use; test only after cost data and authority exist |
| Per-outcome pricing | Aligns the price with a useful result | Disputes about acceptance; hard task selection; work may fail after consuming resources | Study, but do not launch with undefined “successful Build” billing |
| Services only | Can produce early cash and direct learning | Founder becomes the product; weak scalability | Use only a bounded pilot/onboarding service tied to repeatable software |

A paid customer-operated product requires a distribution/license decision. **Default recommendation:** retain the current private license during pilots; make export formats and integration contracts clear and portable. Consider opening a narrow connector or client when distribution evidence and provider terms justify it. Do not open-source the entire product merely to obtain assumed subscription access. License and provider-program changes remain separate decisions.

### Initial offer hypotheses

- **Individual:** test $49/month for one person, customer-controlled execution, and explicit provider usage. This is a comparator, not the primary launch recommendation.
- **Small team:** test $199/month for up to five users in one workspace, shared review/recovery, and customer-operated runners. Larger repository counts must not hide unlimited support or compute promises.
- **Agency:** test $499/month for up to ten users and multiple isolated client workspaces, only after isolation and attribution are qualified.
- **Assisted pilot:** test a $500 fixed fee for one supported repository, two onboarding sessions, a four-week evaluation, and a final outcome report. Provider/compute spend requires its own agreed limit. No open-ended custom engineering or production SLA.

Offer one coherent package to a given cohort. Do not launch three plans before identifying the buyer. Test the team offer first, use individual and agency alternatives as explicit comparisons, and record rejection reasons. A $500 pilot is a proposed willingness-to-pay test; it is not a statement that current unqualified software is ready for customer production.

Current comparison points include [Conductor's free/$50/$60 tiers](https://www.conductor.build/pricing), [Cursor's $20 individual/$40 team entry points](https://cursor.com/pricing), and [OpenHands' local/cloud/enterprise packaging](https://www.openhands.dev/pricing). These packages contain different usage and support terms. They bound the competitive context; they do not determine Agent OS's price.

## Illustrative unit economics

Calculate contribution per paid account as:

**Software revenue − vendor-paid model usage − infrastructure/storage − payment costs − expected refunds/credits − support labor.**

Customer-paid model usage is excluded from vendor contribution but included in customer total cost. Subscription use is not free: it consumes a customer's allowance. Unknown provider charges remain unknown. Track successful and failed attempts, reviewer usage, setup, storage growth, and recovery.

The table uses illustrative payment costs of 3% + $0.30 per monthly charge, a 5% revenue reserve, and support valued at $60/hour. These are assumptions, not processor quotes or observed Agent OS costs. Vendor-paid inference is zero because this scenario uses customer-paid providers.

| Scenario | Price/month | Infrastructure/month | Support/account/month | Payment + reserve | Contribution | Contribution rate |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Individual | $49 | $4 | 0.25 h = $15 | $4.22 | $25.78 | 52.6% |
| Small team | $199 | $15 | 0.5 h = $30 | $16.22 | $137.78 | 69.2% |
| Agency | $499 | $35 | 1.5 h = $90 | $40.22 | $333.78 | 66.9% |

These contributions exclude fixed engineering, marketing, taxes, and other overhead. They are not net profit. Adding $100 of vendor-paid inference to the team case reduces contribution to $37.78. One additional support hour reduces it by another $60. This is why a beautiful product with reliable self-service recovery has direct economic value.

At these assumed contributions, a $5,000 monthly contribution requirement needs approximately **194 individual accounts, 37 team accounts, or 15 agency accounts**. This is simple sensitivity math, not a customer forecast or a take-home income estimate. Churn, acquisition cost, payment failures, and capacity can change the result materially.

Record two views of support: cash paid and economic labor cost. Do not count the same founder salary twice when building the full company model. Indefinite retention also needs a storage model: bytes retained per accepted result, artifact sizes, deduplication, compression, restore frequency, and customer-managed storage. “Self-hosted” does not eliminate maintenance or support.

### Founder capacity and acquisition effort

Contribution alone does not show whether a founder can obtain and support the accounts. For a planning example with 37 team accounts, assume qualified-opportunity-to-paid conversion of 20%, two hours per qualified opportunity, three onboarding hours per new account, and 0.5 recurring support hours per account/month. At 2% monthly account churn, replacing 0.74 accounts/month requires 3.7 qualified opportunities: about 7.4 sales hours, 2.2 onboarding hours, and 18.5 recurring support hours, or **28.1 founder hours/month before incidents, engineering, or initial lead sourcing**. At 5% churn the same assumptions require about **42.6 hours/month**. These fractional account counts describe scenario averages, not predicted individual customers.

Acquiring the first 37 accounts at those assumptions takes 185 qualified opportunities, 370 sales hours, and 111 onboarding hours before recurring support. Qualified opportunities are already a subset of all contacts. Do not present this as a fast path to income without measuring recruitment and conversion. At 10% conversion, sales effort doubles. At 80% conversion it falls, but that assumption needs especially strong evidence.

Replace assumptions with observed cohort values for lead sourcing, demonstrations, conversion, churn, onboarding, routine support, and incidents. Report assisted-pilot purchases separately from recurring software continuation. Record discounts, the actual buyer, and unpaid founder rescue. Keep this workload view separate from contribution accounting so support labor is not deducted twice.

### Budget and quota experience

Before a paid route begins, show who bills, what is metered, which limit applies, and what happens when it is reached. Preserve work when a provider refuses more usage. Switching to a paid alternative requires explicit consent and valid existing authority. A budget display must show whether enforcement is a hard cap, a best-effort monitor, or an estimate.

OpenAI's current documentation separates identity from plan usage and limits commercial participation. Do not assume the existing Codex CLI adapter makes Agent OS a registered commercial integration. Treat program approval and production integration as separate milestones. [Quickstart](https://developers.openai.com/siwc/quickstart), [plan-use behavior](https://learn.chatgpt.com/docs/sign-in-with-chatgpt)

## Distribution

The first acquisition channel should be **founder-led demonstrations to qualified small teams**, followed by a supported one-repository pilot. The demonstration must show a real result, one interruption or failure, recovery, and the final endpoint. A prerecorded montage of successful agent activity is insufficient.

Prepare, but do not send without authorization:

1. A short invitation focused on a recent real workflow: “I’m studying how small teams review and finish agent-authored changes. Could we walk through one recent change, including where someone had to intervene?”
2. A three-minute product demonstration with accurate timestamps and observed evidence.
3. A clear pilot page: supported environment, what is included, data handling, cost boundaries, support scope, and how to stop/export.
4. A first-result tutorial and troubleshooting guide.
5. A comparison explaining where Agent OS fits alongside existing coding agents and GitHub.

Later channels can include an MCP integration, supported provider/client partnerships, open integration examples, useful technical writing, and customer referrals. Evaluate each by qualified activation, repeat use, and paid conversion. Do not spend on broad advertising before activation and retention work. Do not measure distribution success by repository stars or announcement engagement alone.

## Acquisition-value analysis

Four first-party cases offer different lessons:

| Transaction | What the announcement establishes | Inference for Agent OS | Limit |
| --- | --- | --- | --- |
| Cognition / Windsurf, July 2025 | Product, brand/IP, people, business, and distribution were part of the deal; announcement reported $82M ARR and 350+ enterprise customers | Product craft can be valuable together with adoption and a commercial engine | Large historical transaction; not a valuation comparable for Agent OS |
| Vercel / Turborepo, December 2021 | Build technology and its founder joined Vercel's developer-platform strategy | A focused technical capability can complement an established platform | Does not prove any specific buyer wants Agent OS |
| Figma / Payload team, June 2025 | The CMS team joined Figma while the announcement committed to continued open-source investment | Design-to-production capabilities and technical talent can fit a product expansion | Team/product integration rationale is not an acquisition formula |
| Stripe / Lemon Squeezy, July 2024 | The seller announced joining Stripe and aligned its merchant-of-record work with Stripe | A complete customer workflow can be an asset alongside technical infrastructure | Different market, economics, and distribution |

Sources: [Cognition](https://cognition.com/blog/windsurf), [Vercel](https://vercel.com/blog/vercel-acquires-turborepo), [Figma](https://www.figma.com/blog/payload-joins-figma/), [Lemon Squeezy](https://www.lemonsqueezy.com/blog/stripe-acquires-lemon-squeezy).

Possible strategic buyer categories are developer platforms, coding-agent providers, deployment/infrastructure platforms, and design-to-software platforms. These are hypotheses about product fit, not target outreach or evidence of interest.

Build assets that matter even without an acquisition:

- Retained paying users who prefer the complete experience.
- A distinctive, consistent product and brand that survives onboarding and failures.
- Reproducible evidence of less supervision or better completion on valuable work.
- Maintainable integrations and supported deployment/update/recovery paths.
- Clear ownership and licenses for code, fonts, assets, dependencies, and customer data use.
- A portable customer history and low-friction exit, without turning customer data into an unauthorized training asset.
- Reliable costs and an operational model that does not require Brian to rescue every account.

Keep acquisition preparation proportional: organized IP/dependency records, honest metrics, coherent architecture, and customer consent. Do not create a theater of enterprise certifications, target valuations, or speculative buyer lists before product evidence exists.

These are selected successful transactions described by their participants. They illustrate possible strategic rationales, not acquisition probabilities or proven causes. The operating plan must remain worthwhile if no acquisition occurs.

## Delivery sequence

The full cross-platform target remains intact. A pilot supports explicitly qualified surfaces; it must not be described as complete native parity. The following estimates are judgment ranges for founder-led work with agents, not measured throughput. Effort does not shrink automatically with more agents.

The original research used one agent; the subsequent review used two independent agents. Their review is not a product-capacity benchmark. Customer discovery and pilot preparation begin alongside the first improvements. A paid pilot depends on a qualified complete workflow, safe customer identity/operation, agreed terms, and authorized outreach. Native Mac, all client platforms, and broad hosted functionality are not universal prerequisites for a customer-operated pilot. Each cohort receives a truthful supported-surface matrix.

The sequence also has explicit craft outcomes. They must land in product surfaces, not remain guidelines:

| Complete outcome | Implementation and acceptance | Existing work to reuse |
| --- | --- | --- |
| Selected visual direction and shared design system | Reconcile the latest accepted references; implement semantic tokens, platform mappings, component/state coverage, accessibility, and real content across the journey | C03 and E28; first improvement calibrates agent production effort |
| Distinctive brand and positioning | Test the proposed promise/name; implement selected app identity and release-ready website/brand applications; retain asset licenses; do not publish or rename before authority | A separate uncovered brand outcome, with C03 components and E30 release/legal constraints |
| Product-wide copy and developer documentation | Consistent action/state/error vocabulary, first-result tutorial, task guides, exact API/CLI/MCP examples, recovery and exit guidance, human and machine-readable references | New cross-surface editorial/docs outcome; reuse C04 errors and E22 setup tutorial |
| Team and attention experience | Workspace invitation, roles, reviewer ownership, concurrent work, stale actions, notifications, and return summaries behave coherently | E05 governance, E18 handoff, C02 journey, C05 notifications; add only uncovered collaboration UI |
| Consented outcome and cost measurement | Report complete outcomes, active attention, failure/recovery costs, recruitment denominators, and paid continuation without silent telemetry | E20 and E30 |

| Stage | Complete outcome | Main dependencies and public changes | Effort assumption | Acceptance and decision |
| --- | --- | --- | --- | --- |
| 1. Coherent entry and review | A person reaches Work, opens an existing Build, finds the result and next action, and returns without confusion | Route choice; hierarchy; title and relationship handling; shared copy/components | 1–2 focused weeks | A01–A06 audit scenarios; no authority regression; improve task comprehension |
| 2. Shared product contract | Web, native, TUI, API, and MCP describe the same Work/Build states and actions | Reuse projections; additive versioned reads/actions; error/replay rules; stable links | 2–4 weeks | Shared fixtures, legacy-client compatibility, stale-action rejection, no duplicate effects |
| 3. First-result and recovery | Supported clean installation, connected provider/runner, first result, clear quota/failure recovery, safe update/export | Existing release and recovery programs; customer identity qualification; provider eligibility | 2–4 weeks | Fresh-account rehearsal; interrupted setup resumes; unpriced cost explicit; uninstall preserves chosen history |
| 4. Cross-surface completion | Existing iOS and terminal clients complete the core workflow; API/MCP users do not need the web UI to finish supported tasks | Stage 2; native contract/device tests; TUI interactions; docs/examples | 2–4 weeks | Web-to-phone-to-terminal continuity; accessibility; product action parity |
| 5. Paid pilot and repeated use | Qualified teams use the complete supported workflow for four weeks and can choose a paid continuation | Safe customer onboarding; support boundaries; instrumented outcomes; no blanket dependency on Mac or every client | Four calendar weeks plus 3–5 founder hours/week for five accounts, to be measured separately from steady-state support | Retention, payment, usefulness, support, and cost criteria below |
| 6. Native Mac experience | A native desktop companion provides project navigation, local context, review, notifications, and connection status | Stable product API; device/runner identity; shared design language; reconcile the existing native-Mac deferral before implementation | 3–6 weeks | Native interaction and accessibility proof; no web-wrapper parity claim; install/update/recovery |
| 7. Broader platform support | Windows/Linux desktop and Android, plus richer iPad editing, meet the same core contract | Evidence of platform demand; maintenance capacity; platform-specific proof | Estimate only after platform spike and customer evidence | Publish supported/unsupported matrix; never infer native support from web availability |
| 8. Adjacent agentic work | Research/design/docs attached to product work have reviewable, versioned results | Evidence of repeated need; domain-specific acceptance and effect controls | Scope after pilots | The same users return and pay for the adjacent workflow; no universal-runtime claim |

Stages 1–4 can share implementation work, but the estimated ranges must not be mechanically added or assumed to overlap perfectly. Preserve the current safety and infrastructure programs; do not relaunch dormant or stopped trials. Do not treat an existing proposal as an active backlog item. When Brian accepts product initiatives, create their work through the established graph/mission path.

**First 30 days:** validate the customer/job hypothesis, settle the direction using concrete references, repair the highest-impact journey seams, and establish the shared interface contract. Aim for a complete supported first-result rehearsal, not a new mockup alone.

**By day 90:** seek evidence from a paid pilot, a coherent supported core journey, and a measured account cost. Native Mac may still be in qualification depending on actual capacity and the identity/runtime dependencies. Day 90 is a decision checkpoint, not a promise that every native platform or general agent domain ships by then.

**Longer term:** complete native targets and expand to adjacent work only when the initial workflow is useful and retained. A failure to establish demand is a reason to change the customer, workflow, or offer before broadening infrastructure.

### Founder operating rhythm

Use one product review each week with actual renders and task outcomes. Use one customer-learning block and one cost/recovery review. Keep each product decision attached to the existing task or research record. Agents perform bounded implementation and verification under repository authority. Brian's attention goes to choosing direction, observing users, and making meaningful product tradeoffs.

Do not turn every visual fix into a strategy project. Do not make every task require a new committee of agents. Maintain a small reference set and shared component states; update them when evidence changes the design.

## Validation program

### Customer discovery: 15 conversations

Recruit, when outreach is authorized, six small-team leads, four technical solo builders, three agency owners, and two enterprise platform leads. Record how each was recruited; avoid a sample composed only of enthusiastic acquaintances. The enterprise interviews test counterarguments, not a commitment to enterprise sales.

Include both single-agent and multi-agent teams. Record recruitment source, eligible invitations, participation, refusals, and reasons for declining a pilot. Negative evidence from qualified nonparticipants is part of the decision; do not study only people already asking for multi-agent coordination.

Ask about a recent real change before showing the product:

1. What did you ask an agent to do, and why?
2. Which tools and models did you use?
3. Where did you have to intervene or repeat context?
4. How did you decide the result was acceptable?
5. What happened when work failed or your session ended?
6. What did the work cost, including review and recovery time?
7. What did you avoid delegating, and why?
8. Who could approve a purchase, and what alternative budget would it replace?
9. After seeing a truthful demonstration, which part would you actually use next week?
10. Would you commit to a defined paid pilot? If not, what would have to change?

Keep observed behavior, recalled behavior, stated preference, and payment commitment separate. Use the product-risk frame of value, usability, feasibility, and business viability to organize findings; do not pretend a usability pass resolves the other risks. [SVPG](https://www.svpg.com/four-big-risks/)

### Usability and design: 8–10 participants

Use at least five participants matching the selected customer, with others from the comparison groups. Counterbalance the order of existing and proposed flows. Keep content and tasks comparable. Let participants use their normal input methods and devices where feasible.

Tasks: connect a supported repository; describe Work; find an interrupted Build; determine what was checked; explain whether it is live; recover a quota/failure state; find and reuse a source; continue the same Work on another surface. Use disposable environments for mutations.

Proposed decision thresholds, fixed before testing:

- At least 8 of 10 correctly distinguish candidate, merge, deployment, and personal acceptance.
- At least 8 of 10 complete the primary review/recovery task without moderator rescue.
- Median time to identify the next valid action ≤15 seconds on the review screen.
- At least 8 of 10 find a named retained source within 60 seconds.
- All required keyboard and screen-reader paths work; no known critical accessibility blocker ships.
- At least 7 of 10 prefer the proposed complete flow after using both, with recorded reasons. Aesthetic preference is reported separately from task success.

For eight participants, use the same percentage targets rounded up and report the denominator. These are internal decision thresholds, not statistically proven market estimates. Do not optimize a prototype merely to teach participants the test answers.

### Paired workflow evaluation: five partners, twenty task pairs

Compare Agent OS with each team's current agent-plus-CI workflow on four representative task pairs per partner. Include a defect, a user-facing change, an interrupted task, and a review/correction task. Avoid replaying the identical solved task for the same person; use matched variants and counterbalanced order. Keep models, repositories, permissions, and acceptance criteria comparable where possible. Record unavoidable differences.

Measure active human minutes separately from wall-clock time and approval waiting. Record accepted outcome, escaped defects, false blocks, missing proof, retries, provider/infra cost, and support interventions. Include failed runs in the denominator. Observe whether the result survives a subsequent ordinary revision; a one-shot demo cannot establish maintainability.

Proposed continuation rule: equal or better endpoint acceptance with no new severe authority/data failure, plus either at least 30% lower median active supervision time or a clear sustained preference accompanied by payment. This allows design and convenience to count without pretending they are security improvements. Report task-level results and uncertainty; twenty pairs do not establish universal superiority.

### Commercial continuation

Recruit five qualified design partners. Seek two paid commitments and at least three accounts that voluntarily use Agent OS in three of the four pilot weeks. Ask those customers to continue at the proposed recurring price after the pilot. Record actual payment separately from an expression of interest.

Report invitation-to-pilot conversion separately from retention among participants. Distinguish assisted-service purchases from recurring software continuation; record the quoted package, discount, buyer, onboarding hours, and rescue hours. Free extensions and founder-operated sessions do not count as voluntary paid product use. A paid request for setup help alone does not validate the recurring software offer.

Aim for at most 30 minutes of recurring support per team account per month after onboarding and approximately 70% contribution in the illustrative team model. These are hypotheses to validate, not reasons to hide support work. A paid pilot that requires several hours of unpaid rescue each week has not passed viability.

Pilot research and onboarding time are separate from steady-state support. Track both, including work Brian performs without charging. Use the first shipped product improvement to calibrate implementation effort before treating any stage estimate as capacity evidence.

If fewer than two partners choose a paid continuation after two meaningful product iterations, reconsider the audience, workflow, or price before building broader platform features. If users like the product but cannot install or recover it, fix those barriers before concluding demand is absent. If critical authority/data failures occur, stop expansion and follow the existing safety procedure.

The metrics follow a goal-to-signal-to-measure approach: measure successful repeated work and user understanding, not time spent in the app or the number of agents launched. [Google HEART research](https://research.google/pubs/measuring-the-user-experience-on-a-large-scale-user-centered-metrics-for-web-applications/)

## Launch and operating readiness

A customer pilot is ready only when the supported installation, identity/access, execution, cancellation, update, evidence retention/export, backup/restore, and support paths have current proof. Explain unsupported environments before taking payment. Do not claim regulatory compliance, certification, or an SLA from repository documentation alone.

For rollout, retain the prior working client/API path until the new path is verified. Use compatibility tests and reversible feature exposure for interface changes. Do not roll back durable history by deleting records. Observe activation failures, stale actions, false completion labels, unconfirmed effects, cost-reporting gaps, and recovery requests. Publish a truthful changelog and support boundary.

Collect only necessary product measurements with clear user choice; no silent telemetry. Customer data is not a freely usable moat. Retain audit history according to the accepted contract, and make export/offboarding understandable. A change to retention or data use requires its own decision.

## What remains unknown after desk research

The target customer's willingness to pay, actual onboarding/support cost, comparative task performance on current models, long-term retention, and native-platform demand remain unmeasured. Public sources and a read-only audit cannot supply those facts. The work above makes them testable without pretending they have already been resolved.

The immediate recommendation is to pursue the complete coding-product experience and a small paid cohort. Preserve broader agentic computing and acquisition as options that grow from customer value, rather than obligations that force premature breadth.
