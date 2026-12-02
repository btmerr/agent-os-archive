# Agent OS multi-model maintainability review

Reviewed commit: `4e33d6ff6b60e7483bb9dbf87a574cc8ee0e272f`  
Date: 2026-08-28  
Scope: `agentos/`, `tools/`, `tests/`, `apps/ios/`, `agentos/web/`, current
architecture and operating documents, the queued graph backlog, and recent
release-gate evidence.

## Method

This review applies the strict structural bar from Cursor's
[Thermo-Nuclear Code Quality Review](https://www.skills.sh/cursor/plugins/thermo-nuclear-code-quality-review),
then adds a multi-model maintenance test:

> Can a capable agent with a smaller context window, a different provider
> protocol, and no private historical memory find the right owner, change one
> behavior, select the right proof, and hand the result to another model
> without reconstructing the whole system?

The added test matters more than a generic 1,000-line rule. Agent OS is meant
to be changed by Codex, Claude, Grok, Kimi, Muse, OpenCode, and future models.
The codebase must therefore optimize for bounded context, explicit ownership,
typed boundaries, local proof, and clean handoffs.

Evidence came from direct source inspection, AST measurements, `slopcheck`,
Git churn, the current architecture projection, the JIT corpus, prior reviews,
the five currently queued Ideas, and the exact-main deploy gate that passed
5,619 tests across 232 modules in 1,137 seconds.

## Verdict

Agent OS has strong correctness primitives but poor change locality. Its best
parts are the workflow reducer, append-only graph, admission controller,
delivery coordinator, prepared-candidate seam, workflow effect queue, and
engine adapter protocol. They show the right destination: small owners with
explicit contracts.

The main composition has not reached that destination. `MissionService` still
owns almost every product and runtime concept. Recent extractions left aliases,
mixins, dynamic fallbacks, and test-double compatibility behind. The monolith
therefore grew around the extracted modules instead of disappearing.

The codebase is maintainable by a few agents that carry extensive historical
context. It is not yet maintainable by a diverse agent team working from the
repository alone.

This is not a request for a rewrite. The highest-leverage move is to complete
the decompositions already underway: move, flip every consumer, and delete the
old surface in the same program.

## Current measurements

| Measure | Current fact | Why it matters to agent teams |
|---|---:|---|
| Production Python | 114,732 lines in 157 modules | Broad but manageable only with reliable ownership maps |
| Python tests | 132,288 lines in 232 test modules | There is more test code than product code, so proof selection is itself a major reasoning task |
| Documentation | 293 Markdown files, about 463k tokens | No model should need to search this whole set to find current authority |
| `MissionService` | 15,103 lines, 353 methods, 64 public methods, 63 imported roots | It cannot fit with its tests and contracts in most model contexts |
| `MissionService` size | about 181k tokens by a simple character estimate | The file alone can exhaust a model's useful context |
| Long service methods | 27 methods at least 100 lines; largest is 550 lines | Agents must simulate large stateful flows before editing safely |
| Service churn | 342 changed-file entries in the 90-day hotspot report | The least local code is also the code changed most often |
| Service facade residue | 43 one-return delegation methods; 117 `getattr` fallbacks | Extracted owners still depend on the old object and permissive test seams |
| Loose payload reads | 2,251 `payload.get(` uses across `agentos/` | Schema knowledge lives in call sites rather than named contracts |
| Structural complexity | 818 high-CC functions and 2,538 near-clone lines across `agentos/` and `tools/` | Local edits have a large regression surface |
| Full release proof | 5,619 tests, 232 modules, 10 shards, about 19 minutes | Safe completion is expensive and focused proof is hard to infer |
| Largest native/web files | `ConsumerViews.swift` 4,133 lines; `app.js` 3,340; `work.js` 2,270 | Product parity requires large, cross-language context |
| Slop baseline record | 115k characters; changed 292 times in 90 days | The ratchet records debt growth almost as often as it prevents it |

The strongest historical signal is the service-size trajectory. The structure
baseline records that an earlier extraction reduced `service.py` to 9,647
lines. It is now 15,103 lines, a 56% increase. The decomposition mechanism can
work, but the repository repeatedly pays a new baseline toll instead of
finishing deletion.

## Findings

### P0 — Decomposition adds owners without deleting the old owner

`MissionService` inherits two mixins, constructs several extracted domain
objects, and then retains forwarding methods for their private APIs. Examples
include admission, mission pages, and workflow effects. This is structural
duplication, not finished decomposition.

The residue already contains a live defect. At
[`agentos/service.py:6450`](../../agentos/service.py#L6450),
`MissionService._touches_protected()` calls
`AdmissionController._touches_protected()`. That method no longer exists. A
direct call raises `AttributeError`, yet the full release gate passed. The
forwarder is not a useful compatibility layer: it is an untested second API
whose contract drifted from its owner.

The code-judo move is to remove `MissionService` as a universal namespace.
Keep one small composition root that constructs domain owners, but route real
consumers directly to those owners. Do not preserve private-method aliases.
Do not use mixins to give one object every capability.

Target ownership:

- `IntentService`: Ideas, planning, approval, and Decisions.
- `RunCoordinator`: admission, placement, launch, poll, and cancellation.
- `CandidatePipeline`: manifest, verification, review, and delivery.
- `SettlementService`: merge, supersession, cleanup, and terminal effects.
- `RecoveryService`: retained-candidate inspection and explicit recovery doors.
- `MissionQueries`: summaries, history, graph windows, and evidence packs.
- `Application`: construction and transaction boundaries only.

Acceptance should measure deletion, not extraction count:

- no forwarding methods to another owner's private methods;
- no production mixin that expands the application facade;
- server and worker call domain owners directly;
- the old method and its tests disappear in the same change;
- no production file remains above roughly 2,000 lines without a documented
  cohesive reason.

### P0 — Test doubles are shaping production architecture

The admission seam explains that `MissionService.__new__` test doubles skip
construction, so production reconstructs a controller from many `getattr`
fallbacks. Similar comments and optional lookups appear through verification,
review, reconciliation, and recovery. This makes absence mean several things:
old object, narrow test double, optional capability, or real degraded state.

That is hostile to static reasoning and cross-model handoff. An agent cannot
tell whether an attribute is genuinely optional or merely tolerated for a
fixture. It also prevents constructors and type checkers from proving that a
service is valid.

Replace `__new__` and partial-object fixtures with explicit builders:

- a frozen `ApplicationContext` containing required dependencies;
- narrow protocols at actual external seams;
- domain test fixtures that construct one real owner;
- fakes implementing the whole relevant protocol;
- no `getattr(self, ..., default)` for required production dependencies.

The rule should be simple: tests adapt to production contracts; production
contracts do not remain partial to accommodate old tests.

### P0 — The architecture contract explicitly leaves the team map unknown

[`agentos/architecture_contract.py`](../../agentos/architecture_contract.py)
is a strong start. It binds facts to an exact repository tree and refuses to
invent authority. Its current output also states the central maintainability
gap plainly. These categories are `unknown`:

- module ownership;
- approved extension points;
- public interfaces;
- platform boundaries;
- generated sources;
- data and migration ownership.

The only declared dependency-direction promise covers `graph.py` importing
view modules. That is valuable but far too narrow for 157 production modules.

Fill the existing projection instead of creating another architecture system.
Add one checked-in, machine-readable module map with:

- domain owner and purpose;
- allowed dependency direction;
- public entry points;
- artifact schemas read and written;
- operational tables owned;
- platform constraints;
- generated files;
- focused tests and release lanes;
- safe extension points.

Planning, review, test-impact selection, and orientation should all consume
this one projection. Unknown must remain fail-closed for authority, but it
should also become visible debt with a shrinking count.

### P1 — Artifact contracts are typed at the envelope and loose inside it

`Node` and `Edge` are typed, but `Node.payload` is only
`Mapping[str, object]`. The code then reconstructs artifact schemas with
thousands of `payload.get` calls, string keys, nullable combinations, and
local validators. Mission validation alone has cyclomatic complexity 100.
Lifecycle state names also appear across many Python, JavaScript, and Swift
files.

This design moves the schema burden into every consumer. Large models can
often infer it. Smaller or unfamiliar models will miss a field, accept a
historical shape in a current writer, or interpret `None` differently.

Use the standard library and preserve the dependency policy:

- frozen dataclasses or `TypedDict` for current artifact payloads;
- one parser and one serializer per current node/event/receipt schema;
- tagged unions for outcome and recovery results;
- enums or literal aliases for lifecycle vocabulary at Python boundaries;
- historical adapters isolated by graph epoch, never mixed into current
  business logic;
- gradual static checking on newly extracted domains before attempting a
  repository-wide typing campaign.

The goal is not maximum annotation coverage. The goal is to make invalid
states unrepresentable at domain boundaries and delete fallback branches.

### P1 — Proof ownership is too expensive to discover

The test suite is strong, but it is not local enough for autonomous change.
There are 232 modules and 132k lines of tests. Several fixtures exceed 3,000
lines. The exact-main gate takes about 19 minutes. The impact selector still
uses symbol-name closure, which is known to flood on common names and defer
work to the deploy gate.

This creates two predictable agent failures: under-testing a change because
the relevant lane was missed, or over-testing until feedback becomes too slow
to guide the implementation.

Use the architecture map as a proof map:

- every domain names a small contract suite;
- every public entry point names its owning test module;
- import and schema dependencies augment symbol closure;
- generated reverse-dependency data is checked for freshness;
- giant fixture files are split by behavior, with shared builders in one
  support module;
- wall-clock waits use the existing load-scaled helper everywhere;
- the full gate remains release authority, but most correct changes receive a
  trustworthy result in under two minutes.

Do not solve this by adding more top-level gate lanes. Preserve the fixed shard
count and improve ownership inside it.

### P1 — The native and web products have their own monoliths

`ConsumerViews.swift`, `app.js`, `work.js`, and `AppStore.swift` require a
large amount of context for ordinary product changes. Lifecycle words and
projection assumptions appear across server, web, and native code. Existing
contract fixtures help response-shape parity, but they do not establish clear
feature ownership.

Split by product capability, not by arbitrary file length:

- Work, Builds, Library, Attention, Brain, Settings, and shared shell modules;
- one view model or controller per capability;
- one shared product-state vocabulary generated or fixture-pinned from the
  server projection contract;
- screen-local tests beside the capability's contract tests;
- no umbrella `ConsumerViews` or `app.js` file that owns unrelated screens.

This makes a web agent, Swift agent, and server agent able to work in parallel
without each loading all three implementations.

### P1 — The structure ratchet documents decline more often than it stops it

`tools/slopcheck_baselines.json` is useful instrumentation, but its exception
history is now 115k characters. It changed 292 times in 90 days. Long prose
entries explain repeated increases to the same hotspots. The result is a
ratchet whose baseline can move with almost every feature.

Separate measurement from debt authorization:

- keep the live numeric baseline small and generated;
- keep historical explanations in Git history or a bounded debt ledger;
- ordinary feature changes may lower a hotspot but may not raise its hard
  ceiling;
- a ceiling increase requires a paired deletion or an explicit owner decision
  in a separate commit;
- add a ratchet for forwarding-method count, dynamic required-dependency
  fallbacks, and unknown architecture categories;
- close a decomposition milestone only when the replaced surface is deleted.

The key measure is architectural half-life: how quickly temporary seams and
old entry points disappear after their replacement lands.

### P2 — Analytics and verification tools are becoming secondary monoliths

The largest measured function is `tools/graphmart.py::factory_report`: 525
lines with cyclomatic complexity 182. `verify_work_browser.py` is 4,027 lines.
Several verification and report functions exceed 300 lines.

These tools encode evidence semantics. They are not disposable scripts.
Separate them into pure query/model/render layers:

- source loading and normalization;
- typed metric records;
- cohort calculations;
- renderers;
- CLI or browser transport.

Each metric should have a small pure function and fixture. A report renderer
must not decide cohort membership while formatting output.

### P2 — Agent maintainability is not measured directly

Slop, complexity, tests, and churn are proxies. The product should measure the
outcome it wants: safe cross-model change.

Create a small changeability benchmark using real historical maintenance
tasks. Run the same tasks with at least four engine families. Include:

- add one workflow transition;
- add one engine capability;
- add one API field with web and iOS parity;
- change one artifact payload schema;
- diagnose and repair one recovery path;
- continue a task from another model's handoff.

Record:

- context loaded before the first correct edit;
- authoritative files consulted;
- unrelated files touched;
- focused-proof precision and recall;
- retries and reversions;
- constraint violations;
- handoff success by a different model;
- final exact-main result.

Use this benchmark to decide whether a decomposition improved maintainability.
A lower line count that increases context or handoff failures is not a win.

## Recommended implementation sequence

### Phase 0 — Stop making the hole deeper

1. Delete or repair the dead `_touches_protected` facade immediately.
2. Refuse new `MissionService` forwarding methods, mixins, and required
   dependency `getattr` fallbacks.
3. Freeze growth in `service.py`, `brain.py`, `server.py`, `runner/verify.py`,
   `ConsumerViews.swift`, `app.js`, and `work.js`.
4. Fill the six `unknown` categories already exposed by the architecture
   contract.

### Phase 1 — Complete one vertical deletion

Start with execution because it combines the highest churn and highest-risk
flows.

1. Introduce a typed `RunCoordinator` context.
2. Move admission, placement, launch, poll, and cancellation consumers to it.
3. Point server and worker directly at it.
4. Migrate tests from partial `MissionService` objects to real coordinator
   fixtures.
5. Delete the corresponding service methods and compatibility aliases.

Do not begin the next domain until the old surface is gone.

### Phase 2 — Extract the candidate pipeline and recovery

Move the 550-line `_verify_and_review_inner` flow behind typed candidate,
verification, review, and delivery results. Then extract recovery as a
consumer of those results. Preserve the workflow reducer as lifecycle
authority. Prefer composition over a new pipeline mixin.

### Phase 3 — Make proof and product ownership local

Connect the architecture projection to test impact, split oversized fixtures,
and decompose web/native surfaces by capability. Add gradual static checking
for the new domains.

### Phase 4 — Prove the result across models

Run the changeability benchmark before and after each major deletion. Stop or
revise a refactor that does not reduce context, retries, or handoff failures.

## What not to do

- Do not rewrite Agent OS from scratch.
- Do not turn local domains into network microservices before local ownership
  is clean.
- Do not introduce a dependency-injection framework.
- Do not create an interface for every function.
- Do not preserve the old facade “for compatibility”; this repository's own
  doctrine rejects permanent compatibility layers.
- Do not add more process prose to compensate for missing code boundaries.
- Do not raise structural baselines as the default price of feature work.
- Do not optimize only for the strongest model. A boundary that only works
  when one model loads 180k tokens is not a boundary.

## Backlog reconciliation

The live graph currently contains five queued Ideas. None covers this
maintainability program. The July brutal review did identify
`MissionService` decomposition, and later work extracted several seams, but
that task is historical while the monolith remains and has grown.

The work should therefore enter the queue as one bounded program with ordered
deletion milestones, not as dozens of independent cleanup Ideas. Its outcome
should be concise:

> A model can identify one canonical owner, edit one bounded domain, run one
> trustworthy focused proof, and hand the work to a different model without
> loading `MissionService` or relying on historical operator memory.

## Final assessment

Agent OS does not need more clever machinery to become maintainable. It needs
fewer simultaneous representations of the same behavior.

The durable design already exists in fragments: typed reducers, explicit
controllers, append-only artifacts, deterministic receipts, and focused
projections. Finish that design. Route consumers to those owners, delete the
facade and test compatibility, make schemas explicit, and measure whether
different models can change the system with less context and fewer mistakes.

That is the shortest path from a sophisticated solo-maintainer system to a
codebase a heterogeneous agent team can safely own.

---

## Operator addendum (2026-08-29, Claude)

The review is verified and adopted with four corrections that change the
execution order, not the diagnosis.

**1. The P0 live defect is confirmed — and it was worse and better than
stated.** `MissionService._touches_protected` forwarded to a method that no
longer exists, and it also had zero callers anywhere in the repository. It
could only ever raise AttributeError. Deleted same-day (commit eca57713).
This is the purest possible specimen of the review's thesis: extraction
left a facade, the facade drifted from its owner, and the full gate could
not notice because nothing exercised it.

**2. Phase 1 must not start with RunCoordinator.** The review recommends
the execution vertical first, but the in-flight Fly execution-stack
program (launch intents, JobEnvelope placement capabilities, execution
cells, clean-machine verification, gate-shard offload — several merged the
same day this review was written) is already rebuilding admission,
placement, launch, and lifecycle around new owners. Extracting a
RunCoordinator from the old code in parallel would build the same
boundary twice and collide on the highest-churn files. Correction: fold
the RunCoordinator target into the Fly program's acceptance (its new
owners become the coordinator; the old service paths are deleted as Fly
placement becomes primary), and start the standalone decomposition with
**MissionQueries** (read-only, lowest risk, immediately shrinks what a
model must load) followed by **CandidatePipeline**.

**3. The changeability benchmark should merge with the queued Program
benchmark idea** (01M0XM6YJ1Q7...: long-horizon Agent OS Program benchmark)
rather than becoming a second harness. One benchmark, two task families:
long-horizon program execution and bounded maintenance changes, both
scored across engine families.

**4. The ratchet critique is partially delivered already.** Baseline-only
merge conflicts became machine-resolved on 2026-08-29 (auto-resolve at the
redelivery path), which removes the most frequent baseline toll. The
remaining reforms stand: a bounded debt ledger separated from the numeric
baseline, and new ratchets on forwarding-method count, required-dependency
getattr fallbacks, and unknown architecture-contract categories — those
three counters are the review's best idea, because they measure deletion
half-life rather than size.

Everything else — the module map filling the architecture contract's six
unknown categories, typed payload contracts starting at the Mission
boundary, test-doubles-to-builders, proof-map locality, and the product
monolith splits — is adopted as written and queued as the next program.
