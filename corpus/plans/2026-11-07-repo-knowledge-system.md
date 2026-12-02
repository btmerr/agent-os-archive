---
title: Repo knowledge system — features, computed status, runbooks, rules as gates
source: repo
fetched: 2026-11-07
topics: feature registry, status page, runbooks, rule registry, graph mart, Pulse, AGENTS.md
kind: research
corpus_status: current
applies: planning, execution
paths: agentos/feature_registry.py, docs/FEATURES.md, tools/feature_status.py, docs/runbooks/README.md, agentos/rule_registry.py, tools/graphmart.py, AGENTS.md, CLAUDE.md
---

# Repo knowledge system

## Owner direction

Brian, 2026-11-07 ~19:15Z: bring back the graph mart and complete the four
recommendations; pause Agent OS and the drain to improve every agent's
understanding of how to use Agent OS; research current practice for large code
bases; rely on files in the repository and mechanical tools, not memory or
context; make behavior as repeatable as possible.

Research: `corpus/research/2026-11-07-agent-knowledge-in-the-repo.md`.

## Pause state

- `brain.enabled` set false at 2026-11-07 ~19:15Z (it was true). Builds already
  running or approved finish; no new planning, approvals or replies by the Brain.
- `engine.slots` unchanged (`claude=4,codex=4,grok=0,kimi=0,opencode=0,muse=0`);
  lowering it was refused because it would void open approval cards.
- Resume: `POST /api/agent/v1/policy/brain.enabled {"value": true}` once this
  plan's landing steps are live, then re-queue the unfinished roadmap items
  (requirement R9).

## Requirements

Each requirement names the check that proves it. "Done" below means landed on
main, live on the core where it has runtime effect, and its check passing.

- **R1 Capability registry.** `agentos/capability_registry.py` lists every
  Agent OS capability once: id, title, one-sentence summary, owner area, the
  modules that implement it, the tests and proofs that prove it, its documents
  and runbooks, its live check, the roadmap or Idea ids that track its work,
  its intent (active, deferred, retired) and a gap line for what is missing.
  Check: `tests/test_capability_registry.py` resolves every module, test,
  document, runbook and live check it names.
- **R2 Coverage ratchet.** Every module in `agentos/architecture_modules.json`
  is claimed by a capability, or listed in a frozen baseline of unclaimed
  modules that may only shrink. Check: the same test fails on a new unclaimed
  module and on a baseline entry that is now claimed.
- **R3 Generated catalog.** `docs/CAPABILITIES.md` is rendered from the
  registry and marked "do not hand edit". Check: the test compares the file
  with a fresh render; `python3 -m agentos.capability_registry --write-doc`
  regenerates it.
- **R4 Computed status.** `tools/capability_status.py` computes, per
  capability: on main (its modules exist on origin/main), deployed (the core
  commit contains the last change to its modules), check passing (its one live
  check passes now), and open requirements for its tracked Ideas, with the
  time observed. No status is typed by hand. Code location and a smoke check
  are not acceptance; requirement-level evidence is (review note in
  `corpus/research/2026-11-07-agent-codebase-audit-proposal.md`). Check:
  focused tests with a fake core and a fixture repository.
- **R5 Generated status page.** The same tool renders a Markdown and HTML page
  from that status, replacing the hand-kept checklist. Check: render test;
  first page published from live data.
- **R6 Runbooks.** `docs/runbooks/` holds one short file per operator task with
  front matter (title, when, last_proven) and sections for steps and
  verification. `docs/runbooks/README.md` indexes them. Recipes now held only
  in operator notes move here. Check: `tests/test_runbooks.py` fails on an
  unindexed runbook, a missing section, or a named `tools/operator.py` command
  that does not exist.
- **R7 Repeated recipes become commands.** `tools/operator.py` gains commands
  for steps operators repeat by hand: read-only core database query, worker
  stack dump, and Fly worker engine login. Check: focused tests of argument
  handling with the remote calls faked; each runbook names its command.
- **R8 Rules and maps.** AGENTS.md and CLAUDE.md point to the capability
  catalog, `docs/RULES.md` and `docs/runbooks/` in a short "where knowledge
  lives" section, and state that a hand repair lands with a runbook or test.
  The two memory-only rules in `agentos/rule_registry.py` get code or a
  recorded reason. Check: rule registry test; docs consistency test.
- **R9 Unfinished roadmap work is visible and queued.** Every roadmap item
  (E01–E30 and the C and PX items the completion program names) appears as a
  capability with its gap. At resume, unfinished items are queued as projects
  with numbered requirements. Check: registry lists them; queue receipts.
- **R10 Graph mart and factory report on the core.** The mart refresh and the
  seven-day factory report run on the core on a daily schedule inside the
  memory-capped reports plane, and `/pulse` serves a fresh report. Check:
  focused tests of the schedule; live report younger than 36 hours.
- **R11 Stale report alarm.** The infra watchdog raises a finding when the
  factory report is older than 36 hours. Check: watchdog test; live finding
  clears once the report is fresh.

## Order

1. R1–R3 registry, ratchet and catalog (one landing).
2. R6–R7 runbooks and commands, migrating operator notes.
3. R4–R5 status tool and first generated page.
4. R10–R11 graph mart and Pulse on the core (needs a release).
5. R8 maps and rules; R9 queue at resume.

## Naming

`capability` already means an execution placement capability
(`agentos/capability_manifest.py`), so the registry is a feature registry:
`agentos/feature_registry.py`, rendered to `docs/FEATURES.md`, status by
`tools/feature_status.py`.

## Progress

- 2026-11-07 19:15Z: Brain paused; research note written; plan written.
- 2026-11-07 19:45Z: R1–R3 built: 33 features claim all 639 mapped modules
  (empty unclaimed baseline), 54 roadmap items carry the 2026-11-06 audit.
  R4–R5 built: `tools/feature_status.py` computes on-main, deployed and
  check-passing states, the observation time, and roadmap requirement counts
  from the live core; first run: 4 check passing, 18 deployed, 9 on main, 1
  check failing (factory report stale). R6–R7 built:
  ten runbooks in `docs/runbooks/` from operator notes, with `core-sql`,
  `stack-dump` and `codex-login` in `tools/operator.py`, all tried live.
  Runbook edits now select `test_runbooks` in the release plan.
- 2026-11-07 19:55Z: landed as b9a80b99. A review note in
  `corpus/research/2026-11-07-agent-codebase-audit-proposal.md` showed that
  "merged, live, verified" overstated what the evidence proves; the states
  are now on main, deployed, and check passing, with the time observed.
- 2026-11-07 20:00Z: R10 cause found. The mart refresh never ran on the
  core (it was a macOS LaunchAgent), and on the core it failed with
  MemoryError: the loader held every payload (2.7 GB) and 1.3 million edges.
  The loader and the incremental change detector now stream rows. On a real
  1.15 GB snapshot from 2026-10-10 the mart is identical in every table, peak
  memory fell from 5,257 MB to 272 MB (520 MB on an incremental pass). The
  report then failed the same way (it read every node payload and all
  edges); it now reads only what its analyses use, and its JSON is
  byte-identical on that snapshot, at 1,005 MB peak instead of 3,154 MB.
  The reports plane runs it daily as its `factory` walk and deletes the
  5 GB mart afterwards. The core never ran the reports plane at all: its
  serve path (`agentos/core_supervisor.py`) spawned only the Brain, so it
  now starts the plane as the Mac path does. R11: the watchdog pages
  `factory_report` when the report is stale or missing and no refresh runs.
  R8: AGENTS.md (CLAUDE.md is a link to it) points at the catalog, status
  tool and runbooks; both memory-only rules already record why no code
  enforces them (RULE-028 is queued as idea g10; RULE-045 governs operator
  reports, which no Agent OS code reads).
- 2026-11-08 01:05Z: live on the core. Release ceab2998 (deployed about
  00:42Z) contains every landing above. Evidence observed on the core:
  - The reports plane runs (`agentos.storage.report_walks`, oom_score_adj
    500).
  - Its factory walk ran 00:58Z to 01:05Z, wrote
    `analytics/factory-2026-11-08.json` (379,468 nodes, 1,418,946 edges, full
    refresh) and deleted the mart; free disk on /data is 20 GB.
  - `pulse_snapshot` reads status ready; the watchdog has no `factory_report`
    finding.
  - The first walk, on release 0dde7d17 at 23:58Z, failed on the 5 s
    interactive statement limit during the restart; 5940136d runs it in the
    job budget.
  - The worker's activity-tick error (thousands per hour) stopped with the
    release (7f08f640).
  - `tools/feature_status.py` against ceab2998: 7 features check passing,
    22 deployed, 4 on main.
  Open: the plane keeps about 2.2 GB resident after the walk, because Python
  does not return freed memory; to be queued as an Idea.
- Also landed on 2026-11-07 because this work exposed them:
  - e129f89e: main was red on test_verification_seam_traces since ec0e004d.
  - cc0996e1: preflight refuses a spec that names a new module without a
    feature claim. Build 01M6VPN5ZP failed at merge for that reason; Codex
    reviewed the rule and it was narrowed.
  - 4bc3c761: AGENTS.md map, and the status page's decisions and changes.
  The generated status page replaced the hand-kept checklist at the same
  artifact link.
