---
title: Planning overhaul — from a project brief to built software
source: repo
fetched: 2026-11-06
topics: planning, ideas, research, decomposition, scope, brain
kind: research
---

# Planning overhaul: from a project brief to built software

Owner direction, Brian, 2026-11-06: stop other work and make a major effort on
the idea, research, planning and task-creation stage. The Brain may get any
power it needs. The only fixed goal: define a large software project up front,
then have Agent OS build it with minimal human involvement.

## What is wrong today

Evidence from the core database, read 2026-11-06.

**Scope is lost after planning.** The backlog audit
(https://claude.ai/artifact/M1keqxhJxmGTNQsVVLFB4r) checked the 46 roadmap
items Brian did not park. 16 are done or nearly done. 20 shipped one piece and
left most of the scope. 6 shipped only a plan document. 4 were never started.
All 30 unfinished items show as closed.

**There is no project level.** The planner sees one idea and must return one
task that fits the size limit (at most 6 files and 5 behavioral checks). A
large idea is cut to its first piece. A merge of that piece retires the idea
(`agentos/service.py` `_retire_origin_idea`). Nothing compares the idea's
acceptance checks with what merged. Follow-ups exist only since 2026-11-03,
were used 23 times, mostly for notes, and a corrective reply erases them.
Program machinery exists (`program_contract`, `program_reducer`,
`program_dispatch`, `program_admission`, `decomposition_preview`), but nothing
creates a Program.

**Specs carry bookkeeping the model gets wrong.** From 2026-10-01 to
2026-11-03, 127 of 165 readiness correction turns (77%) ended still blocked.
The top causes were clerical: the structure-ratchet lane (17), host-proof
command form (21), command-line smoke coverage (15+), the test interpreter (7),
Mac-pinned class selection (7). The 2026-11-03 planner change moved most of
this into code. Since then 88 of 103 planning jobs succeeded. The blocks that
remain are host-proof form (10), oversized specs (4) and contradictory scope (4).

**Builds churn.** In the last 21 days 204 Builds merged and 295 were
cancelled: about 110 after they failed, 87 after a pull request that never
merged, and 39 replaced before they ran. A delivered task costs about 2.4
Builds.

**Research is not acted on.** The weekly research queues nothing by design.
All 18 research briefs are dormant.

## Principles

1. **Scope is a contract.** A project's requirements are written once as a
   numbered list. Agent OS proves each one delivered before it calls the
   project done. Nothing is dropped silently.
2. **The model decides; code keeps the books.** Anything a rule can compute,
   a compiler fills in. The model writes behavior, criteria and test intent,
   not argv lists, baselines or proof plumbing.
3. **Check feasibility while planning.** A task that needs a proof no host can
   run is refused before approval, not after it runs.
4. **Plan the whole, build in pieces.** The size limit splits work. It never
   drops work.
5. **Every planning failure becomes a rule.** A recurring failure turns into a
   compiler step or a decomposition check, never a longer prompt.
6. **The Brain runs projects.** The Brain owns a project from brief to close
   and holds the authority to do it. Brian decides only what only he can.

## The new pipeline

1. **Brief.** Brian (or the Brain, for its own improvement work) writes a
   project brief of any size. It becomes a Project with a repository and a
   status.
2. **Research, when needed.** The Brain lists the unknowns that change the
   plan: unfamiliar technology, external services, design choices. Each
   becomes a research task that returns findings with sources and a
   recommended choice. Questions only Brian can answer are asked once, in one
   batch.
3. **Requirements.** The Brain writes numbered requirements, R1 to Rn. Each is
   observable and has acceptance checks. This list is the scope contract.
4. **Task graph.** The Brain splits the requirements into tasks. Each task
   names the requirements it delivers, the tasks it depends on, and fits the
   size limit. The graph is stored as a Program revision, reusing
   `program_contract`. Code checks the graph before anything runs:
   - every requirement is covered by at least one task;
   - every task fits the size limit;
   - every proof a task needs can run on a known host;
   - a plan document never covers a requirement for working behavior;
   - each group of requirements ends in an integration task that proves them
     together.
5. **Task specs.** For each ready task the model writes the goal, observable
   criteria, test intent and scope boundaries. A spec compiler adds the base
   commit, verification commands, host proofs, baselines, smoke commands and
   limits. Readiness then judges only what needs judgment.
6. **Build.** The existing run, verify, review and merge path. The review also
   confirms which requirements the task delivered.
7. **Close-out.** A merge marks its requirements delivered. A project or idea
   closes only when every requirement is delivered and its integration proof
   passes. A failed task is re-planned with its failure attached. Progress is
   shown per requirement.

## What the Brain may do

Proposed standing authority for projects:

- create and revise projects, research tasks, requirement drafts, task graphs
  and task specs;
- approve task graphs and task specs inside an approved project;
- launch, retry, re-plan, split and cancel the project's tasks;
- change Agent OS planning code itself through the pipeline, or by direct
  operator landing when the pipeline is blocked.

Kept with Brian: changing requirements he approved, spending money,
credentials, security posture, destructive Git, and product decisions he
reserved (brand and design).

## Build order

### Phase 1: make "done" mean done

1. **Requirements on ideas.** The first planning turn records the idea's full
   scope as numbered requirements. Each task spec names the requirements it
   covers and maps each to its success criteria. A merge marks them
   delivered. The idea is retired only when all are delivered. Otherwise it
   returns to the queue as partly delivered, with the open requirements, and
   is planned again. This replaces model-chosen follow-ups. Legacy ideas with
   no requirements keep today's behavior.
2. **Fix the dependency cleanup.** A prerequisite counts as landed when its
   history has a merged Build or its closing note cites a commit or pull
   request. A re-queued prerequisite is followed to its new id. A dependent
   idea is flagged, never dropped.
3. **Give directly submitted ideas a queue status**, so a stopped planning
   conversation leaves a visible open idea.
4. **The spec compiler owns host proofs.** Host proofs are derived from the
   affected test modules and from what each host can run. The model no longer
   writes them. This removes the largest remaining readiness block and the
   "host proof cannot run here" failures.

### Phase 2: plan whole projects

1. Project node, requirements stage and one approval card.
2. Decomposition stage that produces a Program revision, with the coverage,
   size, feasibility and integration checks above.
3. Program dispatch wired into the Brain's drain.
4. Per-requirement progress view.

#### Phase 2 detail (written after Phase 1 was built)

Phase 1 already lets a caller queue an Idea with a fixed requirements list,
and keeps it open until all of it ships. One Idea is built one piece at a
time, so a large project needs several Ideas that can run side by side.
Phase 2 adds that layer on the existing queue instead of a new store:

1. **Project Idea.** A project brief is queued as an Idea tagged `project`
   with the full requirements list. The drain never plans it as a Build.
2. **Decomposition turn.** The planner reads the brief and the repository
   and returns groups: a title, the requirement ids the group delivers, the
   groups it depends on, and a short text. Code checks the answer: every
   requirement is in exactly one group; a group fits about three Builds; the
   dependency graph has no cycle; no group of only documents covers a
   behavior requirement. A failed check goes back to the planner with the
   exact finding.
3. **Child Ideas.** Each group becomes a queued child Idea with its
   requirements fixed, a `derived_from` edge to the project, and a
   `## Dependencies` section naming the exact child Idea ids it waits for.
   The existing queue, planner, review and close-out then do the rest.
4. **Project close-out.** The project Idea retires when every child has
   retired with all its requirements delivered. Deferred requirements are
   shown, never hidden.
5. **Progress view.** One API read and one screen: each requirement of the
   project with delivered, in progress, open, held or deferred, and the
   Builds behind it.
6. **Deferral.** The Brain may defer a requirement it cannot deliver, with a
   reason. A deferred requirement no longer holds the Idea open, and the
   project shows "N deferred" and does not count as complete.

### Phase 3: research and learning

1. Research task class with structured findings that feed requirements.
2. The weekly research proposes ideas into the queue instead of dormant
   briefs.
3. A planning-failure classifier that turns recurring failures into compiler
   rules.

### Phase 4: prove it

1. Re-run the 30 unfinished roadmap items as one project.
2. Build a held-out new project in a sandbox repository, defined up front.

## How success is measured

- **Coverage at close:** every requirement delivered or explicitly waived.
  Today the roadmap shows 16 of 46.
- **Builds per delivered task:** today about 2.4. Target 1.3 or lower.
- **First-pass readiness:** share of specs accepted with no correction turn.
- **Owner touches per project:** requirements approval plus genuine decisions
  only.

## How it gets built

Phase 1 changes the planner and the close-out that the pipeline itself depends
on, so the operator builds it directly with focused tests and lands it
serially. From Phase 2 on, the overhaul is itself run as the first project:
its task graph is written by hand, the pipeline builds what it can, and the
operator lands directly where the pipeline stalls.
