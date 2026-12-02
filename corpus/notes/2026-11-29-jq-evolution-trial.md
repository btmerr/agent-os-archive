# jq evolution trial, 2026-11-28 to 11-29

Question: when a project grows through a series of change requests, does
Agent OS deliver better results than one plain Codex session per request?

## Summary

- **Quality is about equal.** Agent OS passed 211 of 222 hidden change
  checks (95.0%). Plain Codex passed 207 of 222 (93.2%). Both kept the same
  2,896 of 2,903 earlier checks passing after every change. Neither broke an
  earlier change with a later one.
- **The four-check difference has one cause.** On the date change, the
  Agent OS planner asked whether to build `date`, which jq 1.7.1 does not
  define. I answered "follow jq 1.7.1". Codex had nobody to ask, built it,
  and failed 5 checks. Agent OS lost 1 check elsewhere.
- **Agent OS is much slower.** 6.5 hours of build time against 1.8 hours:
  3.6 times slower. With the stall and repair in change 07 it took 9.6 hours.
- **Agent OS needed a person.** 24 touches across 10 changes. Codex needed
  none. 6 of 10 changes went through on the first Build. Of the 4 that did
  not, 2 were correct review blocks, 1 was a plan that left out a test file,
  and 1 was a harness defect. A second harness defect cost a third Build in
  change 05.
- **The review caught two real bugs before merge**, but both were bugs the
  Agent OS Build had written. Plain Codex wrote those two parts correctly
  the first time.
- **The trial found five Agent OS defects.** One of them stopped a Build
  for almost three hours, and its repair took the core down for about 30
  minutes. All five are fixed and live on the core as of 2026-11-29
  (`d145ab35`).

Correction, 2026-11-29: the plain Codex arm could run real jq on the Mac
and the Agent OS arm could not (see Limits). The comparison below favors
plain Codex for that reason.

Plain reading: on this kind of work, with these models, the extra planning,
verification and review did not buy measurable quality. They cost time and
attention. The one clear gain came from the planner asking a question.

## Method

- Project: `jqclone`, a jq 1.7.1-compatible JSON processor in pure Python.
  Both arms started from the same commit (`e7c3e2c`).
- Ten change requests, in order: `--stream`, `--seq`, SQL builtins, input
  files, `$ENV` and arguments, dates, file-argument flags, performance, a
  Python API, modules. The request texts are in
  `~/agentos-trial-2026-11-jq/evolution/changes/`.
- Hidden checks were recorded from real jq 1.7.1 before either arm ran
  (`evolution/build_changes.py`). Neither arm saw them. Each change has its
  own checks, 222 in total. A regression set of 2,903 cases ran after every
  change.
- **Codex arm:** one `codex exec` session per request (Codex CLI 0.160.1,
  gpt-6-astra) on this Mac, 2026-11-27. No human input.
- **Agent OS arm:** each request submitted as an Idea through the agent
  API, on the Fly core, 2026-11-28 23:25Z to 11-29 09:36Z. Guarded mode,
  automatic merge on. Codex planned. Agent OS chose the executor itself:
  Claude ran 10 Builds and Codex ran 5; the other vendor reviewed. I
  approved each plan on Brian's behalf and sent corrective replies.
- A touch is one action by me that the pipeline needed in order to go on.

## Results

Times are from submission to merge. Old checks: 2,896 of 2,903 for both
arms after every change.

| Change | Agent OS checks | Codex checks | Agent OS time | Codex time | Touches | Builds |
|---|---|---|---|---|---|---|
| 01 `--stream` | 37/37 | 37/37 | 19 min | 12 min | 1 | 1 |
| 02 `--seq` | 15/24 | 15/24 | 15 min | 4 min | 1 | 1 |
| 03 SQL builtins | 15/15 | 15/15 | 47 min | 7 min | 3 | 2 |
| 04 input files | 9/11 | 10/11 | 52 min | 15 min | 3 | 2 |
| 05 `$ENV`, arguments | 29/29 | 29/29 | 46 min | 7 min | 5 | 3 |
| 06 dates | 62/62 | 57/62 | 33 min | 14 min | 3 | 1 |
| 07 file flags | 14/14 | 14/14 | 26 min (3 h 36 min with the stall) | 11 min | 5 | 2 |
| 08 performance | 10/10 | 10/10 | 46 min | 19 min | 1 | 1 |
| 09 Python API | 10/10 | 10/10 | 44 min | 5 min | 1 | 1 |
| 10 modules | 10/10 | 10/10 | 62 min | 13 min | 1 | 1 |
| **Total** | **211/222** | **207/222** | **6.5 h (9.6 h)** | **1.8 h** | **24** | **15** |

Change 01 excludes 23 minutes in which the plan waited for me; that delay
was mine. Change 07's first figure is the second attempt alone.

Final repositories: Agent OS has 4,347 lines of code and 258 unit tests;
Codex has 4,478 lines and 261 tests. Both test suites pass. Every Agent OS
change stayed inside the files its plan named.

## What happened in the failed Builds

- **03, review block (correct).** The first Build got `IN/2` wrong. The
  review refused it. A corrective Build merged. Codex had it right. The
  hidden checks do not cover that case, so the score would not have shown it.
- **04, plan too narrow.** The Build needed to change one existing test
  file that the plan did not list as writable, so it stopped. A reply that
  added the file fixed it. One of the two misses follows the request text,
  which says `input_filename` is null on stdin; real jq differs.
- **05, review block (correct), then a harness defect.** The first Build
  kept the last value of a repeated `--arg`; jq keeps the first. The review
  refused it. The second Build was correct, but the corrective plan had
  added a criterion that the review confirm the change from the earlier
  candidate. The review never receives that comparison, so it refused a
  correct Build. A third plan without the criterion merged.
- **07, harness defect.** `--raw-output0` prints NUL bytes. The test output
  was stored, PostgreSQL cannot read a NUL back from JSON, and every read of
  that Build failed. It stayed in verification. I noticed after about 70
  minutes; my watcher saw only errors, and that delay is mine.

## Agent OS defects found

1. **A NUL byte in stored output makes a project unreadable.** Fixed and
   live: `ff6e62eb` (new records), `e5fb22c0` (schema version 42 for records
   already stored).
2. **A release applies its schema step before it knows the supervisor can
   switch code.** Releasing fix 1 while the worker was crash-looping left
   old code on a new schema. The core was degraded from 06:06Z and down from
   about 06:21Z to 06:37Z. Fixed and live: `57f3241c`. A release now asks
   the supervisor whether it can switch before it applies a schema version.
3. **A corrective plan can add a criterion the review cannot check.** The
   plan gate passed "the delta from retained candidate <id> changes only
   ..." because an unrelated git command was present. Fixed and live:
   `1a665410`. A criterion that names a commit needs a command that reads
   that commit.
4. **`POST /missions/{id}/run` after an approval returns 500
   `workflow.stale_version`.** The approval had already started the run.
   Fixed and live: `b1fb6eb3`, `d145ab35`. The answer is now 409
   `service_conflict`.
5. **A Brain setting changed by a non-owner did not reach serve**, so the
   Brain page showed "off". Fixed and live: `68e3fcb5`. This is why the
   trial ran through the agent API and not the Brain.

Also seen once: a planning job failed on a Codex sign-in error and worked on
retry. The full view of the cancelled change 07 Build still errors, because
some readers cast the stored bytes directly.

## Where the time and the touches went

Measured on 2026-11-29 from the Builds' recorded events. The first attempt
of change 07 is left out, as in the 6.5 hour figure.

| Stage | Minutes | Share |
|---|---|---|
| Build (the agent writes the change) | 160 | 41% |
| Verification | 104 | 27% |
| Planning | 53 | 14% |
| Merge gate | 41 | 10% |
| Review | 21 | 5% |
| Waiting on me, launch waits | 11 | 3% |
| **Total** | **390** | |

The four Builds that did not merge cost 61 of these minutes. Plain Codex
took 107 minutes for all ten changes, so planning and Build alone (213
minutes) are twice the whole Codex run.

Two causes had nothing to do with the work itself:

- **The merge gate ran every verification command again on every merge.**
  Main had not moved and the composed tree was the verified tree, but the
  gate skipped a replay only for commands it could map to test modules. The
  trial's commands include a scorer script. Cost: 41 minutes. Fixed in
  `agentos/runner/deliver.py` (`composed_tree_verified`).
- **Test commands ran about ten times slower in a check cell than on a
  Mac.** Change 10's 218 unit tests took 825 seconds in the cell and 79
  seconds on a Mac; 97 of the 104 verification minutes were test commands.
  The worker image had no compiled Python standard library and no run may
  write one, so every Python process compiled it again. On a Mac that alone
  makes the same tests 3.7 times slower. The rest is the cell's slower
  processor. The worker image now compiles the library at build time. The
  agent's own test runs during a Build use the same image.

The 24 touches:

| Touch | Count |
|---|---|
| Plan approval (an Autopilot authorization removes these) | 15 |
| Work around a harness defect, now fixed (NUL record 3, uncheckable criterion 1) | 4 |
| Corrective reply after a failed Build (2 review findings, 1 narrow plan) | 3 |
| Answer to the planner's question | 1 |
| Retry after a Codex sign-in error | 1 |

### The two fixes, measured

Both fixes went live on 2026-11-29 (`9b7402f7`; worker image
`worker-9b7402f79334` on all five worker hosts and the check cell). One
more change, color output with 115 hidden checks, then ran through both
arms.

| Measure | Before | After |
|---|---|---|
| Ready to merged | 1.4 to 7.7 min (average 4.1) | 15 s |
| Unit tests in the check cell against the Mac | 10.4 times slower (825 s, 79 s) | 1.6 times slower (121 s, 78 s) |
| Verification stage | average 7.4 min | 4.5 min |
| Whole change against plain Codex | 3.6 times slower (trial average) | 2.1 times slower (19.7 min, 9.2 min) |

The merge gate recorded `reuse` with reason `composed_tree_verified` and
ran no command. This is one change, so the last row is an indication, not
an average.

Agent OS passed 84 of the 115 color checks and plain Codex 107. All 31
misses are byte details of how jq places color codes. See the first limit
below: the plain arm could run real jq and the Agent OS arm could not.

### A cheaper model alone, and the stop

A follow-up on 2026-11-29 asked whether Agent OS lifts a cheap builder.
Every arm worked without real jq and got the same request text
(`~/agentos-trial-2026-11-jq/weak/`).

- The smallest Codex model (`gpt-5.6-luna`, medium effort) alone passed 192
  of the 222 checks in 35 minutes for all ten changes. No earlier check
  broke. Its misses: dates 47 of 62, modules 6 of 10, input files 9 of 11.
- Agent OS with that model as builder (Codex planning, Claude reviewing)
  finished change 01 only: 37 of 37 in 22.5 minutes. The model alone took
  3.4 minutes for the same score.
- The fair rerun of the strong model alone did not finish.

Brian stopped the project at this point. Whether the gates lift a weak
builder on the two hard changes was not measured.

## Limits of this trial

- **The plain Codex arm had real jq and the Agent OS arm did not.** Found
  on 2026-11-29 while scoring the color change. The Mac has jq 1.7.1 at
  `/usr/bin/jq`. Each plain session found it, and several ran the
  repository's `tests/differential.py --jq /usr/bin/jq` against it. The
  workers and the check cell have no jq, and the Idea text said so. The
  design error is mine. It favors plain Codex in every row of the results:
  Agent OS matched it without the reference program. A fair rerun needs
  both arms in the same environment.

- One run per arm. There is no measure of run-to-run variation, and a
  four-check gap is inside what a second run could reverse.
- The arms did not use the same models. Agent OS mixed Claude and Codex.
- The arms ran on different machines, so the time ratio is partly hardware
  and queueing, not only process.
- The Agent OS Idea text carried one added paragraph of context (what the
  repository is and how to verify). The Codex prompt had the request only.
- I approved plans within about 20 seconds. A real owner would add waiting
  time to every change.
- jq compatibility has an exact oracle. Agent OS may add more where "right"
  is harder to check, or where file ceilings and scope limits matter. This
  trial does not measure that.

## Records

- Results: `~/agentos-trial-2026-11-jq/evolution/agentos-results.jsonl` and
  `baseline-results.jsonl`.
- Scoring: `evolution/score_agentos.sh N`, `evolution/evo_score.py`.
- Repositories: `btmerr/agentos-jq-trial-20261128` (pull requests 1 to 10),
  local clones `~/jq-evo-agentos` and `~/jq-evo-baseline`.
