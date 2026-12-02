---
title: Completion program — finish all outstanding project work
source: repo
fetched: 2026-11-06
topics: program, goal, projects, completion, planning
kind: research
---

# Completion program: finish all outstanding project work

Owner: Brian. Started 2026-11-06. Run by the operator with Agent OS.

## Goal

All outstanding project work is complete, entirely. That covers every
partly built roadmap item, the never-built ideas, the research items marked
build-now, the retirement of the SQLite graph store, and the release work
(UI revamp, public docs, GitHub collateral, marketing website).

## Success criteria

The goal is met only when every one of these holds, checked on the deployed
core, not on a branch:

1. Every requirement of every project below shows "delivered" in
   `GET /api/agent/v1/projects/{id}`. A deferred, held or unknown requirement
   counts as not done.
2. Every project Idea has retired with the reason "Delivered", never
   "Closed".
3. Projects that wait on an owner decision are complete too: the decision is
   asked once, answered, and the work then delivered.
4. The SQLite graph store is gone from `agentos/`, with a check that stops it
   from coming back.
5. Main is green, the deployed commit contains all of it, and the hourly
   end-to-end check passes.

## Working rules

- Focus on building the features. Fix a bug when it blocks that work, not
  otherwise.
- A requirement is delivered only by working behavior with tests and review.
  A plan or specification document never delivers a behavior requirement.
- Each project is queued through the project planner once it is live, so
  Agent OS builds it piece by piece and closes it only when every requirement
  ships (corpus/plans/2026-11-06-planning-overhaul.md).
- Work that the pipeline cannot verify yet is built directly by the operator
  and agents, then landed with focused proof.

## Order

### Stage 0 — planning overhaul (prerequisite, in progress)

Land requirement tracking, deferral and whole-project planning, and verify
them on the core. Done when a real project brief is planned, queued and its
first child merges on the deployed core.

### Stage A — foundation, built directly now

1. **Pipeline foundation.** PostgreSQL server in the sandbox image that
   contained verification uses, one fast shared test database per test run,
   and host proofs routed at planning time to a host that can run them (or
   refused with a reason) instead of failing at landing.
2. **Core stability at scale.** GitHub issue #1241: ordinary reads stay
   bounded as history grows, report walks leave the serve process, memory
   stays bounded. A monitor for the core's own logs pages on tracebacks,
   refusal floods and database timeouts.

### Stage B — queued as projects once project planning is live

3. Retire the SQLite graph store (convert 170 test modules, remove 227 split
   code paths, delete the store).
4. Execution isolation: E02, side-channel hardening (brief 17), sealed
   acceptance (brief 15), the adversarial suite (E25).
5. Effects, approvals and interrupts: E06, E09, E27, C08.
6. Security findings and recovery: C13, E24, E21.
7. Agent protocols and review surfaces: E16, then E17.
8. Dependent programs: E12.
9. Measured improvement: E20, then E19 and E26.
10. Work, Builds and Library completeness: PX03, PX05, C05, C06, iOS project
    names.
11. Phone and iPad: E18, PX10.
12. Install and first result: E22.
13. Product copy and public docs: PX02.

### Stage C — after owner decisions

14. Multi-user and teams: E05, PX04.
15. ChatGPT sign-in (C07), macOS app (PX06), Linux desktop (PX08), adjacent
    work (PX11), hosted service (E23).

### Stage D — release

16. Public cleanup and GitHub collateral.
17. UI revamp.
18. Public documentation (merges with 13).
19. Marketing website.

## Size

About 201 buildable requirements and roughly 225 Builds in projects 4 to 13,
plus about 25 to 40 for the SQLite retirement, the held work in 14 and 15
(about 69 more requirements) and about 55 release tasks.

## Tracking

Each roadmap item is its own Agent OS project (POST /api/agent/v1/projects),
so its progress view lists exactly that item's requirements. The stages above
group them. A dependent project's first group waits for the last group of the
project it needs. Requirement sources: the 2026-11-06 ledgers (E items, C and
PX items, never-built ideas and research briefs) and the release readiness
plan. The SQLite retirement is queued as a brief only, so the planner plans
the whole project itself; that is the end-to-end test of project planning.

## Owner decisions needed

Asked once, in one batch, on 2026-11-06, as a private page where each answer
is saved (https://claude.ai/artifact/4VM4LK7uLmyimc4ZzSJyV2): the release decisions (name, license, public
repository, domain, visual direction, commercial stance and others) and the
held roadmap decisions (second approver and multi-user cutover, hosted
service, ChatGPT registration, macOS and Linux desktop targets, adjacent
work, package publication, paid test resources).

## Autonomy window result (2026-11-06 07:41 UTC to 2026-11-07 07:41 UTC)

The window ran in autonomous decision mode against the five convergence-stretch
criteria. It did not meet them. Brian changed direction partway through: the
planning overhaul, this completion program, and "act as me" with permission to
fix blockers directly. From then on the operator fixed blockers by hand, so the
window measures Agent OS with an active operator, not alone.

| Criterion | Result |
| --- | --- |
| Zero operator touches | Not met. 39 operator commits landed on main in the window, and the operator merged 5 Builds by hand. |
| Needs you at most 3 cards, none older than 2 hours | Not met. One Brain reply card for the iOS picker Build waited from 04:28 to about 06:40 UTC. |
| At least 3 backlog Builds merged with no operator touch | Met. 29 of 34 merged Builds merged with no operator action on their merge. |
| Hourly end-to-end check passes | Not met. The check skipped while releases waited for idle; its last six records are skips. |
| Main stays green | Not met. test_effect_gateway had been red on main since 2026-11-04 until f010395f; test_codex_session_resume failed on every Mac until ceabced5. |

What worked on its own: the Brain planned, approved and dispatched Builds under
the Autopilot grant; most merges and both releases (14f0fd3b at 03:34 UTC and
012ec8c5 at 06:54 UTC) ran without the operator.

What needed the operator, by cause:

- Gate gaps: a new helper script or JS twin a new test runs, and iOS files
  tests read through joined paths, had no release proof the gate could find
  (3d497d03, f326f0c3, e644f9a9, 3c847652).
- Test defects visible only on Fly or the check cell: the cost-check test put
  its extension in the "agentos" schema (4fd604ea); a proof fixture lacked
  what the access broker needs (3b0d30c8).
- Planner replies rejected for a missing kind (8af7d771 fixed one cause;
  ad3486d9 keeps an excerpt so the next one shows its cause).
- iOS screen changes on Linux Machines cannot retake simulator screenshots;
  the operator recaptured them on the Mac (c9909942, 3c847652).
- Two new Fly Machines were never enrolled for the project, and the second
  Codex Machine needed Brian's login; it ran its first Build at 07:05 UTC.

A Build stranded at the pre-landing gate earns one automatic correction.
When that correction failed (over the six-file limit) or waited on an owner
card, the Build stayed parked, so the operator merged it through the gated
landing path (PRs 1564, 1571 and 1572).
