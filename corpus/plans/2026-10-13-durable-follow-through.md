# Durable follow-through

Brian approved implementation in a new worktree and a PR. This task does not
authorize merging main, production deployment, changing grants, or starting
new production jobs. The source worktree is
`/Users/owner/.codex/worktrees/durable-follow-through/agent-os-v1`.

The requested behavior is that an approved outcome keeps a durable next action
or a precise blocker. A temporary landing wait survives a submitting session
and worker restart. A finished attempt does not by itself satisfy the outcome.

Implementation uses the existing native Jobs and operator landing spool.
Native jobs keep their immutable admission, original principal/project/Goal,
candidate binding and delivery receipts. The operator spool retains its
existing human CLI authority and remains bound to its submission host; it
cannot impersonate a native Mission/Goal or execute a laptop path on the core.
The resident worker supervises due work without model polling. No gate, scope,
deadline, cancellation, revocation, or uncertainty check may be bypassed.

Ownership: native continuation agent owns landing_jobs, service_jobs, jobs and
landing_continuation plus native tests. Operator continuation agent owns
operator.py, landing_queue and its supporting tools/tests. Root owns worker
lifecycle, outcome/status projections, module declarations, docs and final PR.
Only one heavy native proof runs at a time. All proof uses disposable state,
PostgreSQL and Git remotes with fake providers.

Acceptance:

- Due work resumes without a new message after the submitting process exits.
- Waiting jobs release execution capacity and remain pending with a due time.
- Worker restart preserves exact request and candidate identity.
- A possible completed push is reconciled before any replay; uncertain effects
  remain blocked. Competing workers cannot issue duplicate effects.
- Changed candidates, revoked/cancelled authority, exhausted limits and red
  gates stop with recorded reasons.
- API/MCP and Brain projections distinguish pending action, waiting,
  reconciliation, a real blocker, and verified outcome completion.
- Commit and open a PR with actual focused test results. Retain the worktree.

Current checkpoint: implementation and bounded agent reviews are complete on
`codex/durable-follow-through`. Final unchanged-source focused proof passed
529 tests in 186.426 seconds with `REAL_EXIT=0`. The modules were
`test_follow_through`, `test_operator_tool`, `test_landing_continuation_operator`,
`test_fastlane_tool`, `test_worker`, `test_planning_jobs`,
`test_architecture_contract`, `test_structure_ratchet`, `test_release_gate`,
`test_brain_landing_native`, `test_docs_consistency`, and `test_invariants`.
Full output: `/var/folders/xd/f42gj59x0l71nsgj4gzxhw8w0000gn/T/operator-prove-uayv1aq4/proof.log`.

`tools/postgres_jobs_proof.py`, `tools/postgres_service_jobs_proof.py` and
`tools/postgres_worker_projects_proof.py` also passed against disposable
PostgreSQL 18 with fake providers. The last covers real multi-project worker
heartbeat publication and revocation stopping the worker group. Recovery and
rejection proofs include original accepting-principal execution, nonowner
refusal, uncertain-effect fencing, candidate/destination drift, hard deadlines,
exhausted budgets, legacy visibility and submitting-session exit.

Concrete review defects were fixed: custom-state lock/receipt consistency,
fetch-origin redirection, missing heartbeat serialization, and a test mock
cached as a real factory. Structural checks pass without raising debt ceilings.
Delivery is a PR from this branch. Merge, deployment and production trials are
excluded. Retain this worktree for review; no production state, grants or
services were changed.
