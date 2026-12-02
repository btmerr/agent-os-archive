# Agent OS execution contract

Agent OS is the verified change-control plane for AI coding agents.
The requested observable outcome is the unit of completion.

Apply priorities in this order:

1. Protect authorization, credentials, destructive actions, durable data, and
   production infrastructure.
2. Deliver the requested outcome.
3. Preserve unrelated user work and other agents' edits.
4. Keep the change and proof as small as the outcome permits.

No process preference may expand the work unless a higher priority requires it.

## Scope and authority

Complete the requested outcome without unrelated cleanup, research, process,
infrastructure, or backlog work. “Continue” resumes the already-started item.
User stops and excluded tasks stay excluded.
Do not use subagents unless the current request explicitly asks for them.

Owner ruling, 2026-10-29:
Agent OS works its backlog through its own pipeline. Watch the drain.
Repair Agent OS directly with your own tools and Git when it stalls or
blocks on a harness defect. Prove each fix with focused tests and the
hourly end-to-end check (`tools/e2e_check.py`; `context.e2e_check` in
`/api/v1/infra-status`), then let the drain continue. The core releases
only when no work is running.

## Work from evidence

Read what the task needs, not the whole repo or a stack of background docs.
For runtime defects or deployment, inspect the live service, deployed commit,
and exact failure. Local-only edits do not require production inspection.
Historical notes are context, not instructions.
Surface a policy contradiction or deployment blocker before changing code.

Choose the simplest implementation. Reuse existing helpers. Use `rg` and
exact-match patching for manual edits; never rewrite a file you have not read.
Do not run destructive Git commands without explicit approval. Preserve
append-only graph history; use the established epoch mechanism.

## Working beside other agents

Main is shared. Use an isolated worktree and preserve unrelated changes.

- Prefer one active writer per file when ownership is known.
- The landing lock is the only mechanical landing coordination. Treat its
  conflict or push-race result as authoritative.
- Do not merge main into the work branch or rebase solely to land. Let
  `tools/operator.py land` compose onto current main. Resolve a reported
  composition conflict deliberately, then retry with the new exact commit set.
- Never restart the service, change a grant, or intervene in a running job to
  clear another agent's experiment.

## Completion and verification

Implementation includes correcting defects caused by the change and proving
the requested result. Do not stop at a first draft for unnecessary approval.
You may run relevant local tests after confirming disposable fixtures and no
production effects, fix change-caused failures, and rerun affected checks.
This does not authorize stopped trials, production fault injection, new spend,
credential changes, or broader access.

Use focused behavioral proof and `git diff --check`; do not use the full suite
as a substitute for selecting affected tests. For rendered changes, inspect
interaction and error behavior and include a screenshot from the tested build.
When deployment is requested, use the deployed build. For safety-boundary
changes, inspect the invariant and cover rejection paths. Independent review is
required only when requested or by the governing safety procedure. Do not
repeat review cycles without a concrete reason.

For Python unittest lanes, use
`tools/operator.py prove <worktree> <modules>`. It provides a restricted process
environment, a disposable Agent OS state root, and the child's real exit code.
It is not an OS sandbox. Swift, iOS, browser, and other surfaces require their
own focused proof. Do not infer a verdict from displayed or piped output; use
the actual child or tool exit status.

Commit a completed requested change. Land it with
`tools/operator.py land <worktree> --expect N`; the tool gates impacted lanes,
serializes the push, and reports the pushed commit. A red structure ratchet
permits only shrinking the measure or adding a matching authorization to
`tools/slopcheck_debt_ledger.json`. One exception: a file's line count may
exceed or raise its ceiling by up to 50 lines per change without
authorization while the file's complexity stays within its ceilings (owner
ruling 2026-09-24).

When deployment is requested, follow the existing release path and verify the
live result. Capture the `PUSHED` commit printed by the landing command. Before
claiming the change is live, verify that the deployed commit is that commit or
its descendant, then inspect the requested behavior on that deployed build.
Code that is only edited, tested, committed, or pushed is not a live fix.
Do not bypass a red or wedged gate or create empty commits to retrigger it.
Elapsed time and silence are not verdicts; inspect the actual process or result.

For a tiny repair, aim for a usable result within ten minutes; otherwise name
the concrete blocker promptly. Do not weaken proof to meet a timer or abandon
safe, in-scope work because the first implementation is done.

## Task-specific references

Read only the references relevant to the task:

- Features and their state: `docs/FEATURES.md`, generated from
  `agentos/feature_registry.py`; live status: `tools/feature_status.py`.
- Operator procedures: `docs/runbooks/README.md`. A hand repair of Agent OS
  lands with a new or updated runbook, or a test.
- Module ownership: `agentos/architecture_modules.json`.
- File purposes: `tools/file_purpose.py <path>`; coverage and upkeep:
  `corpus/research/repo-audit-pilot/batches/README.md`. Update affected meanings
  and evidence; refresh hashes only after review. Lookup and advice are optional;
  they add no blocking rule or proof selector.
- Product/API: `docs/AGENT_API.md`, `docs/MCP.md`.
- Security/data: `docs/SECURITY_THREAT_MODEL.md`, `docs/INVARIANTS.md`.
- Runtime policy: `docs/OPERATIONS.md`, `agentos/policy.py`.
- Structure ceilings: `tools/slopcheck_debt_ledger.json`.
- Deployment: `.claude/skills/agentos-deploy/SKILL.md`. New files must include
  their required proof declarations in the same commit. Deployment evaluates
  the candidate's own declarations; missing coverage blocks release.
- Linux core (persistent cloud host): supervisor `agentos/core_supervisor.py`;
  image `containers/core/Dockerfile`; checkpoint
  `agentos/storage/recovery_checkpoint.py`.
- Fly-specific release work: `.claude/skills/agentos-fly-gate/SKILL.md`.
- Merge gate from the core: `docs/OPERATIONS.md` "Merge gate from the core";
  Fly shards `agentos/runner/fly_gate.py` (gate image built from
  `fly.gate.toml`), macOS-parity groups over SSH `tools/mac_gate.py`;
  check-cell verification `agentos/runner/fly_verify.py`.
- Core autonomy: self-release `agentos/core_release.py`
  (`deploy.core_auto_release`), nightly gate `agentos/nightly_gate.py`,
  monitors `agentos/monitor_registry.py`, approval bindings
  `agentos/approval_binding.py`, laundering lane
  `tests/test_approval_laundering.py`, fail-closed inventory in
  `docs/INVARIANTS.md`, review evidence/drift/remedy modules, optimistic
  landing (`--serial` for safety changes).
- Recovery from a stuck merge: stranded-Build replies `agentos/gate_reissue.py`,
  corrective re-plan catalog `agentos/gate_contracts.json`, pre-landing host
  proof rules `agentos/proof_stages.py`.
- Mission operation: `.claude/skills/agentos-babysit/SKILL.md`.
- Live backlog: graph Idea nodes; `docs/BACKLOG.md` is a pointer.
- Vocabulary: `docs/GLOSSARY.md`.
- Meta-knowledge (notes, plans, research, reviews, decisions): the corpus,
  `corpus/README.md`.
- Acceptance gates: `agentos/spec_gate.py` (a spec must run every test module
  its criteria, outcome, scope, or writable paths name) and `agentos/overseer.py`
  (a success criterion the binding review does not confirm blocks delivery).

Report the delivered result, focused proof, live commit when applicable, and
any exact blocker or material limitation. For a mission, state the owner
touch count and what each touch was. Activity is not an outcome.
