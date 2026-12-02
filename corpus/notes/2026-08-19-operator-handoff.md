# Operator handoff — Agent OS backlog drain

Status: **retired point-in-time handoff; do not operate from this snapshot**

Current work, Decisions, and mission state live in the graph. Current operating
procedure lives in `docs/OPERATIONS.md` and the operator skills.

Written 2026-08-19 for a fresh Claude Code session picking up this work.
Repository: `~/agent-os-v1` (btmerr/agent-os-v1, private, main).

## What you are doing

Brian's directive: drain the idea backlog so attention can move to the
product, its user experience, and finally running the harness against a
project other than itself. (The originally named candidate project was
withdrawn by the owner on 2026-08-20.)

You act as the operator of a running system. You do not write most of the
code. You keep the mission pipeline saturated, approve or revise specs,
resolve merge conflicts, repair the deploy gate, and file the defects the
throughput exposes. Direct commits are for small mechanical repairs that
unblock the pipeline; anything touching product behavior goes through a
mission so it gets binding review.

## Live state at handoff

- `origin/main`: `7e682b2d` (#685, graph verify_integrity aggregate).
- Deployed: `bdd505a9`. Deploys lag main by a few commits; the continuous
  deploy LaunchAgent picks up green candidates on its own cycle.
- Open decisions: none.
- Active missions: 5.
  - `01M0B39NDZJTEE2W6TQBK5Z1N6` APPROVED — WP 2.4, repository-identity consumers.
  - `01M0B28R3QX3AEWZJ238GWE2ZK` RUNNING — WP 4.7, WorktreeAllocation identity-only.
  - Three in DRAFT_READY whose pull requests I already merged by hand
    (#680, #683, #685). They settle when the harness observes the merge and
    raises a `merged_head_mismatch` decision; answer `supersede`.
- Queued ideas: the agent API reports 61 for this repository, 34 of them
  from the PR #642 simplification audit (phase 2: 2, phase 3: 4, phase 4: 9,
  phase 5: 11, phase 6: 4, phase 7: 4). A raw graph count of every
  `status=queued` Idea node returns ~535, which includes legacy and
  other-repository items. Trust the API number for this repository and
  verify before quoting either figure to Brian.

## How to drive the system

Everything goes through one CLI:

    cd ~/agent-os-v1
    python3 tools/mcpcall.py <tool> '<json>'

Tools you will use constantly: `list_missions`, `show_mission`,
`list_decisions`, `answer_decision`, `list_queued_ideas`,
`plan_queued_idea`, `submit_idea`, `reply`, `retire_idea`,
`retry_planning_job`, `show_planning_job`, `retry_pipeline`, `retry_run`.

`answer_decision` takes `choice`, not `answer`.

The Brain (the resident operator agent) is driven over HTTP:

    TOKEN=$(cat ~/.local/state/agent-os-v1/agent-token)
    curl -s -X POST -H "Authorization: Bearer $TOKEN" \
      -H "Content-Type: application/json" \
      -H "Idempotency-Key: <unique>" \
      https://jammy.example.ts.net/api/agent/v1/brain/message \
      -d '{"agent_role":"operator","message":"/follow-up ..."}'

Goal grammar: `/goal`, `/follow-up`, `/steer`, `/pause`, `/resume`,
`/complete`, `/supersede`, `/delegate-approvals`.

Operator helper scripts live at `~/.local/state/agent-os-v1/operator/`
(copied out of `/tmp`, which does not survive a restart):

- `resolve-pr.sh <PR> "<test modules>"` — clone, merge main, union the
  shared baseline file, re-measure the structure ratchet until it
  converges, sync the gate manifest, run the named tests, and only push
  and merge when the suite prints `OK`.
- `agentos-fleet.sh` — watch active missions; wakes on an open decision, a
  failure state, or a mission leaving the active set.
- `agentos-drive.sh` — same, plus planning-job status from
  `/tmp/agentos-plan-jobs.json`.

Run watchers with `run_in_background: true` and read the output file when
the completion notification arrives.

## The operating loop

1. A watcher wakes you with an open decision, a failure, or a landing.
2. For a spec approval: read the mission, check the base commit is current,
   check the writable paths match the idea's declared planning bound, then
   `answer_decision` with `approve`. Push back with a `reply` into the
   planning conversation when the spec is wrong; the approval card refuses a
   bare `revise` without conversation context.
3. For a Brain trust ratification: verify the action it took actually
   matches the evidence, then `ratify`. This is how the Brain graduates.
4. For a blocked auto-merge: run the resolver script.
5. Keep planning saturated. When missions drop below about four, plan the
   next tranche of ideas.

## Traps, and what actually works

These cost real time. Each fix is one move.

- **Never operator-merge a pull request while its mission shows
  RECOMPOSE_BLOCKED or any re-verify red.** GitHub reporting MERGEABLE is
  necessary, never sufficient; the red is usually semantic and invisible to
  a textual merge. I broke main this way once.
- **`base_freshness` blocked.** The canonical checkout at
  `~/Agent OS Repositories/btmerr/agent-os-v1` only advances its local
  `main` through the harness's own merge flow, so operator merges leave it
  behind. Fast-forward it (`git merge --ff-only origin/main`) before
  retrying anything.
- **A retried planning job cannot clear `base_freshness`.**
  `retry_planning_job` re-enters `Planner.start`, which by design never
  refreshes a pinned snapshot. Use a `reply` into the conversation instead;
  reply turns refresh. If there is no conversation, retire the idea and
  resubmit it.
- **`oracle.reply_schema_invalid`** is a transient claude flake. Plain
  retry works.
- **Only codex and claude hold the Oracle planning schema.** kimi, grok, and
  opencode fail it; muse is executor-only by design. Codex was quota-dead
  through 2026-08-18 with a reset at 20:29 the following day, so everything
  ran on claude.
- **The Brain's own transport can die silently.** Its provider quota
  exhausting shows up only as `last.status=error` on `/brain/status` while
  the goal still reads active. `brain.transport` is a hot policy key —
  switch it with a POST to `/api/agent/v1/policy/brain.transport`. An idea
  is filed to make this page the operator and fail over on its own.
- **Never put commit-message requirements in a spec.** The delivery layer
  generates the squash subject, so the executor cannot satisfy them, and
  the reviewer correctly rejects the result forever. PR #673 shapes subjects
  mechanically; leave it to that.
- **Verification commands must be focused, non-spawning unittest modules
  plus `git diff --check`.** No inline `python -c`, no
  `tests.test_continuous_deploy`, no shell wrappers. The deploy gate carries
  the hazardous modules.
- **Structure ratchet reds.** Growth is reconciled automatically at merge
  since #675, but a downward re-record after a shrink still needs a manual
  commit. Read the failure text; it names the exact live measure to record.

## Immediate next actions

1. Answer the three `merged_head_mismatch` decisions with `supersede` as
   they appear for #680, #683, and #685.
2. Let WP 2.4 and WP 4.7 land; resolve their pull requests if auto-merge
   blocks.
3. Plan the next tranche. Phase 4 has nine ideas left and phase 5 has
   eleven; both have internal dependencies, so read each idea's stated
   dependency line before planning it. WP 3.2 and WP 3.5 unlock now that
   their parents merged.
4. Re-run the grok research task Brian asked for. It targets
   `https://x.com/jackyk02/status/2089421448784023553` and should produce
   improvement ideas for Agent OS. Two attempts died with their sessions;
   run the sweep in the foreground so it cannot be stranded again.

## Defects this drain uncovered

Filed as ideas, several already fixed and merged: pinned snapshot refresh
(#654, #662), zombie decisions (#661), the recovery loop (#665), terminal
claim extraction (#666), lease sharding (#669), tracked-files ratchet
(#670), impact closure for string and alias patch targets (#671, #672),
delivery subjects (#673), planning capability registry (#674), merge-time
ratchet reconciliation (#675), manifest-first test-impact (#676, #683).

Still open as ideas: Brain transport failover and paging
(`01M0AY8S4YKDC7QZJBMVMS63SF`), retry refresh parity
(`01M0AYTFQ82R8B70KKSD0QJ6YC`), canonical checkout head lag, executor
commit shaping.

## Where durable state lives

- Project memory: `~/.claude/projects/-Users-owner-agent-os/memory/agent-os-v1-project-state.md`.
  Update it at checkpoints; it survives compaction and session death.
- Deploy skill and the canonical serve line: `.claude/skills/agentos-deploy/SKILL.md`.
- Cockpit: https://jammy.example.ts.net (tailnet, phone-pinnable).
- Graph: `~/.local/state/agent-os-v1/graph.sqlite3` (read-only queries are
  fine; never write to it directly).
