---
title: Agent OS adjacent work specification — sourced feature specifications (PX11)
source: repo synthesis against commit d1f49ddd81f8f255f9ca4bf09415e455351d56fb with corpus references linked inline
fetched: 2026-10-30
reverify: 30
topics: adjacent-work, px11, library, work, specification, versioned-results, acceptance, planning
kind: research
corpus_status: current
applies: planning
---

# Sourced feature specifications as versioned Agent OS results

This is the PX11 specification: one adjacent job, its full workflow on the existing Work and Library surfaces, and staged implementation. It is a proposal. It creates no endpoint, schema, task, customer message, price, rename, pilot or spend. Module claims were checked against the files at commit `d1f49ddd81f8f255f9ca4bf09415e455351d56fb`. Paths that do not exist at that commit are marked as gaps.

PX11 shares the outcomes owned by these Ideas. It reuses those outcomes and does not take ownership of them:

| Idea ID | Owned outcome reused by name | How PX11 uses it |
| --- | --- | --- |
| E20 | Proof of customer value | Provides the evidence that the job recurs and the measurement of accepted outcomes, active review minutes and cost per accepted result. PX11 records those facts and does not create a second measurement system. |
| E28 | Reviewable product intent and visual acceptance | A specification is the product-intent packet. It carries version-bound feedback on the exact proposal. PX11 adds no separate design authority. |
| E14 | Review-to-reusable workflow | Any repeatable procedure drawn from accepted specifications goes through E14's approval and evaluation. A single accepted specification is not a reusable rule. |
| E15 | Governed context and learning | When an accepted specification becomes context for later Work, it carries its source authority, scope and freshness. Superseded revisions cannot gain policy authority. |
| PX03 | Unify Work and Build contracts across API, MCP and terminal clients | Document results use the same Work and Build identities, states and actions on every client. PX11 adds no client-specific lifecycle. |

## Job selection

**Chosen job: a sourced feature specification for a planned product change.** A team lead or founder asks an agent to research and write the specification for one change before it is built. The specification covers the user outcome, relevant states, constraints, the options considered, cited sources and the acceptance method. It is reviewed and corrected as an exact versioned document. The owner accepts it. Its accepted sections are then attached to the Work for the coding Build that implements it. When the same change is revised later, the result is a new revision of the same document. Earlier revisions are kept, not replaced.

This is the only job PX11 specifies. Other adjacent jobs are listed below with the reason each was not chosen.

### Customer-work evidence

Each item is a concrete statement in the 30 September product-experience research. The limit column says what it does not prove.

| # | Evidence item (file path and section) | What it establishes | Limit |
| --- | --- | --- | --- |
| 1 | `corpus/research/2026-09-30-agent-os-product-experience-delivery.md`, "Delivery sequence", stage 8 "Adjacent agentic work" | The adjacent stage is "Research/design/docs attached to product work have reviewable, versioned results". It is accepted only when "the same users return and pay for the adjacent workflow". | A planned stage, not observed demand. It is scoped after pilots. |
| 2 | `corpus/research/2026-09-30-agent-os-product-experience-strategy.md`, "Coding first or general agentic computing?", row "Adjacent product-development work" | Research, design, specifications and documentation should "stay connected to software outcomes". The stated requirement is "versioned non-code results and explicit acceptance". For a report, the abstraction "maps to sources and an accepted document". | Reasoned comparison. No customer interviews were available. |
| 3 | `corpus/research/2026-09-30-agent-os-product-experience-specification.md`, "Build and maintain the experience with agents", production loop step 1 | Every complete behavior starts with "Write the user outcome, relevant states, constraints, and acceptance method". The job recurs once per product behavior in the target customer's own loop. | Describes the founder's intended loop, not a measured customer frequency. |
| 4 | `corpus/research/2026-09-30-agent-os-product-experience-specification.md`, "Review the result" and "Recover and reuse" | Review must show "For research, provide the artifact and source summary". Accepted results can be attached "to later Work with source/version references". Corrections "remain appended successors". | A specification of the product surface, not evidence of use. |
| 5 | `corpus/research/2026-09-30-agent-os-product-experience-specification.md`, "Product model and information architecture" | "Library should initially favor human-readable research, decisions, specifications, and accepted results." | A design direction. It does not measure how often Library is used. |
| 6 | `corpus/research/2026-09-30-agent-os-product-experience-strategy.md`, "Ranked friction hypotheses", priority 7 | The user goal "Find prior knowledge and resume context" has the stated response "provenance, search, and direct reuse". | Ranked by impact and evidence strength, not by population frequency. |
| 7 | `corpus/research/2026-09-30-agent-os-product-experience-audit.md`, "6. Find retained material" and finding A06 | The live Library listed 926 mixed materials, including product documents next to standalone icons. Some retained sources were unavailable. Search worked. A06 asks that users "find a relevant retained source without knowing ingestion internals". | One read-only audit session with no user study. |
| 8 | `corpus/research/2026-09-30-agent-os-product-experience-sources.md`, "Internal evidence and prior work", I07, I08 and I14 | On the same day, the repository produced a competitor review, a feature catalog and an independent review with backlog reconciliation. Each was a research or specification document feeding later product Work. | Dogfooding by one owner. It is not customer evidence. |

Items 1 to 6 cite customer-facing workflow statements. Items 7 and 8 are observed product and dogfooding facts. None is a customer interview, payment or retention measurement. E20 has not yet supplied that evidence for any adjacent job. The selection is therefore the job best supported by the current evidence. It is not a demonstrated demand.

### Why this job

- It is attached to a coding outcome the selected customer already owns. The strategy's first recurring workflow is a reviewable software change. A specification is the step before that change.
- Its endpoint is an accepted document. No message is sent and no customer record is changed. Delivery semantics close to the coding product are enough, plus explicit acceptance.
- It uses the Library foundations that exist today: retained versions, section identity, reviews, drafts, promotion and attachment to Work.
- Repeat use can be observed. A specification is revised whenever its feature changes, so the same document and Work are used again.

### Rejected alternatives

| Alternative job | Reason not chosen |
| --- | --- |
| Release communication and changelogs for customers | Its endpoint is external communication. That needs publication authority, recipient scope and retraction semantics that do not exist. The strategy row explicitly notes "some external effects". Customer messaging is also outside this mission's authority. |
| Product-wide copy and developer documentation | The delivery document already gives this to the "Product-wide copy and developer documentation" outcome (C04 errors, E22 tutorial). Documentation files also already go through the ordinary coding Build path as repository changes, so specifying it here would duplicate that owner. |
| Visual design exploration and reference boards | E28 and C03 own this. E28 states that "prototype images never count as tested application evidence". Acceptance depends on renders and the design system, not on a text document with sources. |
| Stand-alone market or competitor research reports | These are usually one-off and have no particular Work as their endpoint. Their freshness decays quickly. The strategy rejects the general knowledge worker as the starting audience. Evidence item 8 shows such reports exist, but it does not show them recurring per customer change. |
| Turning completed runs into reusable procedures | E14 owns this job. A successful run alone is not an approved reusable rule. |

## Workflow from request to accepted result

The workflow has five stages. The Work, Build and Library nouns are unchanged. The specification is a Markdown document written into a configured Library source root by an ordinary Build. Library then retains and versions it. Gaps are named with the module they would need. No such module exists yet.

| Stage | What happens | Existing module (path) | Gap and proposed module |
| --- | --- | --- | --- |
| 1. Request | The owner creates Work: "Specify <change> for <project>". The Work names the target document path inside a configured Library root, the questions the specification must answer, and the endpoint. Alternatively, the request starts from Library: a retained passage becomes a draft, and the owner promotes it into an Idea. | `agentos/work_product.py`: Work is the root Idea, and saved revisions are `supersedes` successors. `agentos/library_candidates.py`: owner-prepared Ideas from exact source passages. `agentos/library_drafts.py`: durable preparation fields (outcome, success criteria, scope, constraints, dependencies). `agentos/library_promotion.py`: owner-confirmed atomic promotion into an Idea. | **Gap G1, result kind.** No Work field says that the expected result is an accepted document rather than a merged code change. `agentos/build_delivery.py` knows only `pull_request`, `merged` and `live`. For untyped missions it infers `live` from words such as "publication", which a specification request may contain. Proposed module: `agentos/work_document_results.py`, which declares `endpoint: merged` plus `result_kind: document` and the target material path. |
| 2. Agent output | A Build runs through the existing Mission, Run, Review and Receipt path in an isolated worktree. It writes or revises the document and records unknowns. Merging the change into the configured root makes it a Library material. | `agentos/build_product.py`: Build state projection. `agentos/build_explanation.py`: what happened and what is waiting. `agentos/build_delivery.py`: requested endpoint and owner merge action. `agentos/runner/worktrees.py`: isolated worktrees. `agentos/library_materials.py`: the read-only catalog over configured roots. | **Gap G1, document result projection.** The Build detail shows a diff and checks. It does not show "this Build produced material X at digest D, with N cited sources and these unknowns". Proposed module: `agentos/work_document_results.py`, a read-only projection that joins the merge receipt to the Library material and digest. |
| 3. Sources and versions | The specification cites retained sources. Each revision of the document is retained immutably, and cited sources are rechecked for freshness. | `agentos/library_archive.py`: immutable `library.material_version` records and aliases, read under current grants. `agentos/library_capture.py`: bounded external capture with retry receipts. `agentos/library_source_registry.py`: owner-registered snapshot sources. `agentos/library_source_adapters.py`: approved files and pinned Git snapshots. `agentos/library_evidence_freshness.py`: rechecks cited identities. `agentos/library_review_evidence.py`: bounded repository evidence. The mission brief names `agentos/library_sources.py`, which does not exist at this commit. Source handling is split across the modules listed here. | **Gap G2, claim citations.** No record binds a section or claim of the document to the exact source versions it cites. A changed or revoked source therefore cannot mark the affected sections as stale. Proposed module: `agentos/library_citations.py`. |
| 4. Review and correction | The owner, and optionally an agent proposal, reviews the whole document or one section and records a disposition. A requested correction starts a successor Build that produces the next revision. The prior revision and its review stay inspectable. The owner then accepts one exact revision. | `agentos/library_reviews.py`: versioned assessments, section identity through `sections()`, and dispositions. `agentos/library_review_http.py`: browser review under existing identity and CSRF checks. `agentos/library_agent_review.py` and `agentos/library_agent_review_jobs.py`: agent proposals with claim-level `evidence_ids` and `uncertainties`, which are never human review. `agentos/library_comparison.py`: scoped comparison and review links. `agentos/work_product.py`: successor Work revisions. `agentos/goal_acceptance.py`: merge-bound acceptance checks, which re-run verification commands and do not judge content. | **Gap G3, section change requests.** A review cannot yet turn "change section S of revision R" into a successor Work revision with that section reference attached. Proposed module: `agentos/library_revision_requests.py`. **Gap G1, acceptance record.** No record says "the owner accepted material X at digest D for Work W". Proposed in `agentos/work_document_results.py`. |
| 5. Accepted-result reuse in Library and Work | Library shows the accepted revision by default, with its revision history. The owner attaches accepted sections to the coding Work that implements the change. That Work shows the exact digest and warns when a newer revision or a stale source exists. A later specification can promote a passage into new Work. | `agentos/library_sections.py`: search, read and attach exact sections with their digest on Work, without starting it. `agentos/library_work_references.py`: read attachments without modifying or starting Work. `agentos/library_comparison.py`: `library.attachment_origin` links. `agentos/library_promotion.py` and `agentos/library_candidates.py`: passage-to-Idea reuse. `agentos/library_organization.py`: Library grouping. `agentos/backlog.py` is a one-shot historical Markdown migration. It is **not** a reuse path, and PX11 must not route accepted results through it. | **Gap G1, accepted-revision filter.** `agentos/library_materials.py` cannot tell an accepted revision from a draft revision. Proposed: a read that `agentos/work_document_results.py` exposes and the catalog consumes. |

Client surfaces (`agentos/web/work.js`, `agentos/web/work-materials.js`, `agentos/web/work-reviews.js`, `agentos/web/work-library-sections.js`) render these states. Under PX03, API, MCP and terminal clients use the same projections. No new navigation destination is added.

## Acceptance, access, recovery and effects

**Acceptance.** Passing code tests do not validate the accuracy of a report. They also do not give anyone authority to send external communications. A green verification run, an independent code review, a merge receipt or an agent review proposal shows only that the document file was produced and checked as a file. None of them shows that its claims are true, its sources say what it reports, or its recommendations are right. A specification is accepted only by an explicit owner action bound to one material digest. Until then the result is "Ready to review", not "accepted". `agentos/goal_acceptance.py` can confirm that the document was merged and that its declared structural checks pass. It must not be shown as content acceptance.

**Authority for external effects.** This job produces an internal document. Nothing in PX11 authorizes sending, publishing or sharing it outside the workspace. If a specification later feeds release communication, that is a separate job with its own authority (see the rejected alternatives). A `live` endpoint or "Publish" action must never appear for a document result.

**Access.**
- Workspaces and projects stay isolated. Library reads go through current configured grants (`agentos/library_materials.py`, `agentos/library_archive.py`). Drafts and promotion are limited to projects where the principal holds the owner role (`agentos/library_drafts.py` `destinations`). Cross-project attachments resolve only through `project_graph` in `agentos/library_comparison.py`.
- Each Build runs in its own isolated git worktree (`agentos/runner/worktrees.py`). It cannot write outside the declared document path, and it cannot read another workspace.
- Credentials stay under customer control. Model provider keys, repository access and any source the agent captures belong to the customer. Agent OS holds no shared credential for research sources. External pages are retrieved only through owner-registered sources (`agentos/library_source_registry.py`) and bounded capture with receipts (`agentos/library_capture.py`).
- Revoked access removes the material, its revisions and its attached sections from every view, including deep links. It does not leave a stale copy that looks current.

**Recovery.**
- Archive, never delete. Every revision stays in `library.material_version` and in Git history. Rejection is recorded as a review disposition such as `superseded` or `not_pursuing` (`agentos/library_reviews.py`). Prior revisions, prior reviews and prior acceptances remain readable.
- Corrections are appended successor Work revisions and new Builds. A failed or stopped Build leaves the last accepted revision in place. A retry repeats only that Build's execution and verification, so it cannot duplicate an acceptance or an attachment.
- An attachment on implementing Work keeps its exact digest when a newer revision is accepted. The Work shows "a newer accepted revision exists" and does not silently change the context.

**Effects.** The only effects are an internal Git merge into a configured root and internal graph records: review, acceptance and attachment. All of them are idempotent under the existing request identity rules. Source capture is a read with a receipt. There are no customer messages, payments or third-party writes.

## Proof plan

**One realistic end-to-end outcome.** In a disposable fixture project with one configured Library root, the owner requests: "Specify how the Build result summary is ordered on narrow screens." This follows audit finding A03 in `corpus/research/2026-09-30-agent-os-product-experience-audit.md`. The proof must observe, in order:

1. Work created with result kind `document`, endpoint `merged` and target path `specs/build-result-order.md`.
2. The Build writes revision 1, citing two retained sources: the audit section and the specification's "Review the result" section. It records at least one explicit unknown.
3. After the merge, Library shows the material at digest D1. Its sources and unknowns are visible on the Work result.
4. The owner reviews the section "Narrow screens" and requests one change. A successor Build produces revision 2 at digest D2. Revision 1 and its review stay readable.
5. The owner accepts D2. Library marks D2 as the accepted revision.
6. The owner attaches the accepted "Acceptance" section of D2 to a new coding Work, "Implement the result order". That Work's references show D2's exact digest.

**Repeat use at the same endpoint.** Later, the owner reopens the same Work: "Extend the specification to tablet widths". A new Build produces revision 3 at the same material path and identity (D3). The proof must show all of the following:
- D1 and D2 remain retrievable by digest, with their reviews and the D2 acceptance unchanged.
- The coding Work's attachment still points at D2 and now shows that a newer revision exists.
- D3 is "Ready to review" until the owner accepts it.
- E20 measures review minutes and cost per accepted revision across both uses, including the correction pass.

**Explicit unknowns.**
- Whether real customers repeat this job often enough to pay for it. E20 has not measured it.
- How long owners spend reviewing a specification compared with writing one themselves.
- Whether section-level change requests are understood without training.
- How citation staleness should be shown when only part of a source changed.
- Whether one Library root per project is enough, or customers keep specifications elsewhere, such as a wiki or tracker.
- The quality of agent-written specifications on customer domains the agent has not seen.

**What does not count as delivery.**
- An opened or merged pull request without owner acceptance of the exact digest.
- Passing unit tests, release gates or `goal_acceptance` checks.
- An agent review proposal or an independent code review.
- A document that exists in the corpus but has not been retained as a Library version.
- A screenshot or rendered mockup.
- An attachment to a revision that was never accepted.
- A demonstration in which a revision was overwritten rather than retained.
- Any founder-operated session counted as customer use.

## Staged implementation missions

Each mission fits the execution envelope: at most 6 writable files and at most 5 success criteria. Each names its focused unittest lanes and the boundary it must not cross. Missions run in order unless noted. None starts until the owner creates it through the established graph and mission path.

### M1 — Document result kind and read-only result projection (Gap G1, read side)

- **Writable files (4):** `agentos/work_document_results.py`, `agentos/build_delivery.py`, `tests/test_work_document_results.py`, `tests/test_build_delivery.py`.
- **Success criteria (4):**
  1. A mission can declare `result_kind: document` and a target material path. `endpoint()` returns `merged` for it and never infers `live` from the request text.
  2. A merged document Build projects its material id, digest, cited source count and unknowns. These are read from existing receipts and the catalog.
  3. Untyped and legacy missions keep their current endpoint behavior.
  4. The projection makes no graph write.
- **Focused unittest lanes:** `tests.test_work_document_results`, `tests.test_build_delivery`.
- **Dependency boundary:** read-only. No acceptance record, no web change and no Library catalog change. M2 starts only after this projection has landed.

### M2 — Owner acceptance of an exact document revision (Gap G1, write side)

- **Writable files (5):** `agentos/work_document_results.py`, `agentos/work_product.py`, `agentos/library_materials.py`, `tests/test_work_document_results.py`, `tests/test_work_product_api.py`.
- **Success criteria (5):**
  1. Only the project owner can record acceptance of material X at digest D for Work W.
  2. A repeated request with the same identity creates no second record.
  3. Accepting a newer digest keeps the earlier acceptance readable.
  4. Work detail shows "Ready to review" until acceptance and "Accepted" only after it. Merge or tests alone never produce "Accepted".
  5. The Library catalog exposes the accepted digest for a material without hiding other revisions.
- **Focused unittest lanes:** `tests.test_work_document_results`, `tests.test_work_product_api`, `tests.test_library_materials`.
- **Dependency boundary:** depends on M1. Acceptance is only a record. It changes no citation, no section attachment and no UI.

### M3 — Claim and section citations bound to source versions (Gap G2)

- **Writable files (4):** `agentos/library_citations.py`, `agentos/library_evidence_freshness.py`, `tests/test_library_citations.py`, `tests/test_library_evidence_freshness.py`.
- **Success criteria (4):**
  1. Citations in a document revision resolve to retained `library.material_version` digests.
  2. A changed or revoked source marks only the citing sections as stale.
  3. A superseded revision cannot gain authority through a later summary (E15).
  4. Citation reads follow current grants.
- **Focused unittest lanes:** `tests.test_library_citations`, `tests.test_library_evidence_freshness`, `tests.test_library_archive`.
- **Dependency boundary:** depends on M1 for the digest. It can run in parallel with M2. Read and staleness only, with no review or attachment changes.

### M4 — Section-scoped change requests to a successor revision (Gap G3)

- **Writable files (5):** `agentos/library_revision_requests.py`, `agentos/library_reviews.py`, `agentos/library_review_http.py`, `tests/test_library_revision_requests.py`, `tests/test_library_reviews.py`.
- **Success criteria (4):**
  1. A review of section S at digest D can request a change. The request creates a successor Work revision that references S and D.
  2. The original revision, its review and any acceptance stay unchanged and readable.
  3. Requests under the same identity are idempotent and do not start a Build by themselves.
  4. Agent proposals cannot file a change request as the owner.
- **Focused unittest lanes:** `tests.test_library_revision_requests`, `tests.test_library_reviews`, `tests.test_library_reviews_native`.
- **Dependency boundary:** depends on M2, because a request references an accepted or reviewable revision. It does not change attachment or reuse behavior.

### M5 — Accepted-section reuse on implementing Work

- **Writable files (4):** `agentos/library_sections.py`, `agentos/library_work_references.py`, `tests/test_library_sections.py`, `tests/test_library_api.py`.
- **Success criteria (4):**
  1. Attaching a section from an accepted revision records that digest.
  2. Work references show "a newer accepted revision exists" when a later digest is accepted, and the attachment is not changed.
  3. Attachments from unaccepted revisions are labelled as such.
  4. Revoked access removes the attachment from every view.
- **Focused unittest lanes:** `tests.test_library_sections`, `tests.test_library_api`.
- **Dependency boundary:** depends on M2 and M3. Server reads only. Web rendering is M6.

### M6 — Work and Library rendering of document results

- **Writable files (6):** `agentos/web/work.js`, `agentos/web/work-materials.js`, `agentos/web/work-reviews.js`, `agentos/web/work-library-sections.js`, `tests/test_library_materials.mjs`, `tests/test_work_entry.py`.
- **Success criteria (5):**
  1. The Work result card shows the document, its source summary, its unknowns and "Ready to review" or "Accepted" from the server projection.
  2. Library shows the accepted revision by default and keeps revision history visible.
  3. A section change request and an acceptance are each one explicit action that the server marks as eligible.
  4. No "Publish" or live action appears for a document result.
  5. The rendered markup is tested without a browser.
- **Focused unittest lanes:** `tests.test_work_entry`, `tests.test_library_materials`. The second lane runs `tests/test_library_materials.mjs` under `node --test`.
- **Dependency boundary:** depends on M1, M2, M4 and M5. Presentation only. API, MCP and terminal parity goes through PX03's shared fixtures and is not re-specified here.

### M7 — End-to-end proof on a disposable fixture

- **Writable files (3):** `tests/test_adjacent_specification_proof.py`, `tests/fixtures/adjacent_specification/request.json`, `corpus/notes/2026-11-xx-px11-proof-record.md`. The note date is set when the mission is created.
- **Success criteria (4):**
  1. The fixture walks the proof plan's six steps and the repeat use through to D3.
  2. D1 and D2 remain retrievable, and the attachment stays on D2.
  3. The proof record states the explicit unknowns and what was not observed.
  4. No step depends on network access or a customer credential.
- **Focused unittest lanes:** `tests.test_adjacent_specification_proof`.
- **Dependency boundary:** depends on M1 to M6. Proof only, with no production change. A live customer proof is a separate E20 activity that needs owner authorization.

## Owner decisions and unknowns

**Owner decisions reserved:**
1. Whether to create M1 to M7 as Agent OS missions, and in what order relative to Tier 1 autonomy work. `corpus/plans/2026-10-13-autonomy-backlog-priorities.md` ranks the PX epics below Tier 1.
2. The default Library root and path convention for specifications in a customer project, such as `specs/` or `docs/specs/`.
3. Whether acceptance is limited to the project owner or can be delegated to a reviewer role. This must reuse the accepted identity and governance design, not new product permissions.
4. Whether an agent review proposal (`agentos/library_agent_review.py`) is offered by default on document results, and at what cost disclosure.
5. Whether this job is offered to pilot customers at all. That depends on E20 evidence that the same users repeat and value it. No pilot, price or customer message is implied here.

**Unknowns that block a stronger claim:**
- Customer frequency and willingness to pay for this job are unmeasured. The current evidence is research statements and one owner's dogfooding.
- Accuracy of agent-written specifications on unfamiliar customer domains, and the owner review time needed to catch errors.
- Whether the existing section identity in `agentos/library_reviews.py` (heading ancestry plus occurrence) stays stable enough across revisions for change requests and attachments.
- Interaction with the unresolved Library information architecture: finding A06 and the C02/C03 visual reconciliation.
- Whether documents kept outside Git, such as wikis and trackers, must be supported for the job to be useful. Supporting them would add connectors and credential handling that PX11 deliberately avoids.
