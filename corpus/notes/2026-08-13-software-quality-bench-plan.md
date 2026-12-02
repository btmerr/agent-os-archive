# Agent OS Software Quality Bench

Status: task qualification completed 2026-08-30 (8 deterministic tasks — 2 Go,
2 Rust, 2 JavaScript, 2 TypeScript — manifest frozen at
`~/.local/state/agent-os-v1/software-eval/manifest.json`); the 96-cell pilot
awaits the owner's task sign-off and a `GROK_API_KEY` for the blinded judge
(jamburgr#724)

## Summary

Replace the toy harness with a real, advisory software-quality benchmark.

The pilot will run 96 paired Codex attempts:

- 8 SWE-bench-Live tasks.
- 2 tracks: raw issue and fixed spec.
- 2 arms: direct Codex and Agent OS.
- 3 repetitions.
- Codex `gpt-5.6-sol`, high effort.
- Claude performs Agent OS's binding review.
- Grok performs the blinded external quality review.

A change counts as accepted only when the official hidden tests pass, the
blinded review finds no material defect, and—on the Agent OS arm—the control
loop reaches a deliverable state.

## Implementation

### External task suite

- Pin `SWE-bench-Live/MultiLang` revision
  `c34e508cb39f09c0369c62cb30bb24a9a86ed379` and evaluator commit
  `70ec57e852e3f2d195790fe71f553e272c691833`.
- Select two tasks each from Go, JavaScript, Rust, and TypeScript.
- Select tasks lexicographically after qualification. Each must:
  - Have a nonempty issue, test patch, base commit, and Docker image.
  - Reproduce the intended failure on the base three times.
  - Pass the gold patch three times.
  - Complete within 30 minutes, four CPUs, and 16 GB.
- Fail preparation if any language has fewer than two qualifying tasks. Do not
  silently substitute another language.
- Check in only the resulting task IDs, public metadata, commands, digests, and
  source revisions. Never check in or expose gold patches, hidden tests, or
  hints.

### Execution tracks

- **Fixed-spec track:** deterministically convert public issue metadata into
  the same bounded spec for both arms. Include the issue, repository-derived
  writable prefixes, official public test commands, regression protection,
  and limits.
- **Raw-issue track:** give both arms the unchanged issue plus "use repository
  evidence; do not ask questions." If Agent OS planning still requests input,
  record `needs_input` as an unsuccessful system outcome.
- Run every cell in a fresh repository, graph, and state root. Never use the
  production graph or production repository checkout.
- The direct arm uses the existing adapter, sandbox, executor, and worktree
  components without planning, approval, verification, or review.
- The Agent OS arm uses the real `Planner`, `MissionService`, approval,
  verification, and independent-review paths. Evaluation approval uses the
  explicit scratch-only actor `software_eval`; it claims no owner authority.
- Stop Agent OS after verified and reviewed work reaches the expected
  local-only delivery boundary. Still grade blocked or failed candidates when
  a candidate patch exists, so the report can identify false blocks and
  escaped defects.

### Verification and grading

- Add a loopback-only public verification broker. It accepts a patch for one
  fixed task and runs only that task's allowlisted public command inside its
  pinned Docker image.
- Give both arms the same broker command. The broker must never expose or run
  the hidden test patch.
- After the candidate is frozen, run the official SWE-bench-Live evaluator
  separately with hidden tests.
- Send the anonymized task and complete patch to Grok using a strict quality
  schema. Do not reveal the arm, model, internal verdict, gold patch, or test
  result.
- Review categories are correctness, scope, maintainability, security, test
  tampering, and unnecessary change.
- A malformed or unavailable judge may receive one identical retry. If it
  still fails, mark the cell incomplete rather than failed and preserve it for
  resume.
- Do not allow provider fallback within an experiment. A changed provider
  would invalidate the comparison.

### Result model and reporting

Replace `harness_eval_run` with:

- `software_eval_experiment`: immutable suite, engine, model, prompt, policy,
  and task digests.
- `software_eval_cell`: one task, track, arm, and repetition with patch
  identity, pipeline result, official grade, blinded review, usage, timing,
  and failure classification.
- `software_eval_run`: final aggregate referencing the exact cell Evidence
  nodes.

Expose these commands:

```text
python3 tools/software_eval.py prepare
python3 tools/software_eval.py run
python3 tools/software_eval.py resume <experiment_id>
python3 tools/software_eval.py report <experiment_id>
python3 tools/software_eval.py compare <run_a> <run_b>
```

The scoreboard gains an advisory `software_eval` block containing:

- Accepted-change rate and completed denominator.
- Direct/Agent OS paired table: both pass, direct only, Agent OS only, neither.
- Quality lift: `(Agent OS only - direct only) / completed pairs`.
- Escaped-defect, false-block, reviewer-catch, and verifier-false-pass rates.
- Cost, tokens, elapsed time, and interventions per accepted change.
- Incomplete and unknown-cost counts; neither may be treated as zero or
  failure.
- Separate raw-issue and fixed-spec results.

Delete the six toy fixtures, their stub runner, and the old `harness_eval`
projection. Historical graph nodes remain untouched.

## Tests and acceptance

- Unit-test manifest validation, upstream digest binding, forbidden hidden
  fields, deterministic selection, result schemas, resume identity, and
  incomplete-result handling.
- Prove both arms receive identical task content, model, effort, execution
  limits, network posture, and public verification access.
- Prove gold patches and hidden tests never enter prompts, worktrees, run
  environments, logs, or Evidence.
- Test official-pass/internal-block as `false_block`,
  internal-pass/official-fail as `escaped_defect`, and judge failure as
  `incomplete`.
- Use fake adapters and a fake broker for deterministic CI coverage.
- Run one real SWE-bench-Live task through all four arm/track combinations
  before the full pilot.
- Run the complete 96-cell pilot, record immutable Evidence, and publish the
  advisory report.
- Keep the deploy gate unchanged. Release blocking requires a later owner
  decision after two complete repeat experiments show stable tasks and
  grading.

## Assumptions

- Docker must be running before preparation. The command fails with one clear
  prerequisite when it is unavailable.
- The first pilot evaluates Codex only. Other execution models become later
  experiments using the same frozen suite.
- Agent OS binding review uses Claude; blinded quality review uses Grok. Quota
  failures pause resumably and do not change providers.
- External hidden tests remain the correctness authority. Model review
  supplements them but never overrides a failing official grade.
- Post-merge production outcomes are outside this external pilot because no
  benchmark change is actually merged or deployed.
