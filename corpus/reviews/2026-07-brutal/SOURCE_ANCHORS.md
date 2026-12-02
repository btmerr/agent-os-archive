# Repository source anchors used by the review

Baseline commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.

This is a navigation map, not a substitute for re-reading current code before executing a task.

| Area | Primary repository anchors | Why they mattered |
|---|---|---|
| Product loop and principles | `README.md`, `AGENTS.md` | Defined one-digest authority, observed facts, external bounds, independent review, anti-goals, and current operating invariants. |
| Mission authority | `agentos/mission.py` | Canonical fields, routing snapshot validation, digest calculation, and base-commit approval check. |
| Artifact graph | `agentos/graph.py` | Node/edge taxonomy, append-only API, payload digests, hash chain, lineage, and mutable operational connection. |
| Workflow and effects | `agentos/service.py` | State updates, queue admission, run launch, verification/review, fix loops, recovery, delivery, merge, memory, notifications, and projections. |
| Independent review | `agentos/overseer.py` | Mechanical drift checks, review prompt/schema, fallback handling, diff truncation, and fail-open Git diff helper. |
| Runtime adapter seam | `agentos/runner/adapter.py` | Demonstrated how little capability information the current interface carries. |
| Engine-specific behavior | `agentos/runner/codex.py`, `claude.py`, `opencode.py`, `grok.py`, `hermes.py` | Provider-specific argv, config, auth, stream parsing, sandbox requirements, and known containment gaps. |
| Write sandbox | `agentos/runner/sandbox.py` | Allow-default SBPL, denied writes, broad reads, writable temp roots, and intentionally allowed network. |
| Process lifecycle | `agentos/runner/process.py`, `agentos/runner/supervisor.py` | Detached supervisors, request directories, group termination, timeout, cancellation, and outcome publication. |
| Worktrees and Git hardening | `agentos/runner/worktrees.py` | Worktree allocation, fixed Git policy, filter-injection defense, host-side commit, and diff stats. |
| Verification | `agentos/runner/verify.py`, `agentos/verification_preflight.py` | Direct host command execution, output capture, timeouts, binary resolution, and vacuous-check detection. |
| Planning | `agentos/oracle/planner.py`, `agentos/oracle/transport.py` | Structured Mission proposal, anti-shrink rules, memory injection, evidence pack, provider transports, and schema handling. |
| Routing and cost | `agentos/routing.py`, `docs/COST_MODEL.md`, `agentos/usage.py` | Static route table, home-repository risk shortcut, incomplete cost visibility, and advisory tiers. |
| Scoreboard | `agentos/scoreboard.py` | Operational metrics and their limits as outcome evaluation. |
| Prior-art and memory | `agentos/memory.py`, `agentos/cooccurrence.py` | Lexical/Jaccard retrieval, co-occurrence propagation, bounded scan, and silent fallback behavior. |
| Skill candidates | `agentos/skillscan.py` | Repeated token/path clustering and adopt/dismiss recording rather than executable skill extraction. |
| Impact analysis | `agentos/impact.py` | Artifact payload diff and graph closure rather than source/runtime dependency analysis. |
| Evidence export | `agentos/evidence.py` | Current evidence pack, chain info, usage, rendering, and stable pack digest concept. |
| Attention and notifications | `agentos/attention.py` | Notification channels, deep links, receipt-based deduplication, and mobile-oriented evidence summaries. |
| Server and security | `agentos/server.py` | Threaded server, background driver, loopback/Tailscale identity, CSRF, bearer auth, backups, and in-memory idempotency cache. |
| Operator UI | `agentos/web/index.html`, `agentos/web/app.js`, `agentos/web/style.css` | Information architecture, mobile overlays, planning streams, decisions, history, graph, scoreboard, and client-local seen state. |
| Tests | `tests/test_service_loop.py`, `test_parallel.py`, `test_sandbox.py`, `test_supervisor.py`, `test_worktrees.py`, `test_recovery.py`, `test_delivery_binding.py`, `test_auto_merge.py`, `test_scoreboard.py`, `test_skillscan.py`, `test_prior_art.py`, `test_impact.py`, `test_evidence_pack.py`, `test_server.py` | Established the real implementation depth and also exposed where tests prove intended sequential behavior rather than hostile/concurrent guarantees. |
| CI status | repository combined status and workflow-run queries | No workflow runs or statuses were exposed for the reviewed commit, so the suite was not independently reproduced in CI during the review. |
