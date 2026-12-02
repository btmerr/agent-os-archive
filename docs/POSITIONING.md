# Agent OS positioning

> **Canonical promise:** Agent OS is the verified change-control plane for AI coding agents.

Agent OS turns an approved software-change outcome into write-contained execution,
guarded-lane observed verification, recorded review, and owner-controlled delivery. It gives
the repository owner a durable account of what was authorized, what ran, what
the run produced, why the result was accepted or blocked, and which exact commit
is available to accept.

Security and integrity wording uses the canonical [claim lexicon](CLAIM_LEXICON.md).

## What is not the wedge

The following are useful commodity capabilities, not Agent OS's differentiator:

- invoking coding agents and routing work between providers
- planning tasks, running commands, and managing retries
- creating branches, worktrees, commits, and pull requests
- presenting queues, status, logs, notifications, and chat interfaces
- connecting tools through CLIs, HTTP APIs, or MCP

## Four differentiators

1. **Exact authority.** One approval digest binds the complete mission content
   and its base commit; a consequential change invalidates that approval.
2. **Mandatory independent recorded review on the guarded lanes** — the
   owner-declared `workflow.guarded_paths`, `workflow.mode=guarded`, and the
   stricter versioned `workflow.mode=high_assurance`; the
   unconditional deploy gate is the floor everywhere else. Delivery requires a
   recorded review by an independent engine with blocking power, with any
   fallback explicitly recorded.
3. **Causal provenance.** Immutable artifacts connect the approved intent,
   execution, observed verification, review, receipts, and delivered result so
   the causal path can be inspected.
4. **Exact-head delivery.** The delivered commit is identified exactly, and the
   repository owner decides whether that exact head is accepted; this
   exact-head delivery keeps final acceptance with the owner.

## Control plane and coding agents

Agent OS is the control plane around the work, not the coding agent doing the
work. Codex, Claude, Grok, and OpenCode run underneath it to plan or execute
changes; Agent OS defines and records their authority, bounds, evidence, review,
and delivery state.

## Known limits

Today the OS directly enforces approval-digest and base-commit binding, mission
state transitions, immutable graph artifacts, receipts, delivery-head checks,
and review gates. Writable-path and resource bounds, worktree separation, and
provider independence also depend on the execution harness and repository
process around the OS. The resulting evidence is useful for review, but portable
third-party verification of the evidence pack is in progress rather than a
delivered capability.
