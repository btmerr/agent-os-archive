# Owner decision brief — skill-improvement tranche deferred behind an evidence gate

**Date:** 2026-08-07 · **Status:** decided — tranche deferred; evidence gate in force
**Decision owner:** Brian

## What this brief records

The owner has deferred the entire skill-improvement tranche. This brief is
the durable record of that deferral: what is superseded, what evidence must
exist before any of it is built, the bounded shape of whatever is proposed
after the gate is met, and the guardrails that remain in force regardless.

## Superseded work

The following queued work is superseded by this decision:

- The six legacy SkillOpt ideas (the original skill-optimization batch in
  the backlog graph).
- Evidence-bound Skill Forge — mission 01KY877Z2CTXNYWZ71KQK17JA0.
- Mission Gym — mission 01KY8744PYEEN3D9AS9DCBF0FD.

Marking these Idea/Mission entries superseded in the live runtime graph is
a separate operational action; this repo-side note is the written record.

## The evidence gate

None of the deferred work is built until there are **two creator-journey
proofs that skill quality is a material constraint on accepted outcomes** —
concrete cases where an outcome was accepted and the quality of the
available skills demonstrably limited it. Until those proofs exist, the
following remain unbuilt:

- skill optimization of any kind,
- nightly proposal machinery,
- mission-gym rollout,
- skill-version dashboards,
- benchmark infrastructure.

## Bounded post-gate proposal shape

When the gate is met, whatever is proposed must arrive in this bounded
shape — not as open-ended optimization machinery:

- **Source-linked settled runs** — every proposed skill change traces to
  the settled runs that motivate it.
- **Counterexamples** — cases where the proposed change would have hurt,
  presented alongside the supporting evidence.
- **Rejected edits** — the edits considered and rejected, with reasons.
- **Applicability bounds** — where the change is expected to hold and
  where it is not.
- **Held-out evaluation** — evidence measured against runs the proposal
  was not derived from.
- **A multi-metric basket** — no single optimizing metric; the basket
  guards against one-dimensional improvement claims.
- **Explicit provider/tool compatibility** — which engines and tools the
  change has been validated against.

## Standing guardrails

These hold whether or not the gate is ever met:

- **No auto-application** — no skill change applies itself; every change
  goes through a human decision.
- **No new graph taxonomy** — the node taxonomy is hard-capped; this work
  admits no new node or edge types.
- **No benchmark gaming** — benchmark infrastructure must not become the
  target being optimized.
- **No platform detour** — this does not become a general skill platform;
  it serves the accepted-outcome evidence only.

## First post-gate action

When the evidence gate is met, the first action is a keep, reshape, or retire
Decision on the deferred tranche — taken by the owner, recorded on the
graph. Implementation of anything in the superseded set remains out of
scope until that Decision is answered.
