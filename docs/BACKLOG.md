# Agent OS backlog

The append-only graph is the sole task queue and status authority. An idea
that is approved to be built exists in exactly one place: as a queued Idea
node in the graph. Use the Work surface, Agent API, MCP, or:

```text
python3 tools/mcpcall.py list_queued_ideas
```

Nothing in Markdown is a backlog. Plans, proposals, research, dormant ideas,
reviews, and notes live in the corpus (`corpus/README.md`). They describe
direction and record what happened; they do not create work and cannot
authorize or report current work. Before acting on any of them, reconcile
with current code and the graph, then submit a bounded Idea or an
owner-authored spec through the normal authority path.

## Where the planning material lives

- Plans and dormant proposals: `corpus/plans/` (`future-ideas/` is the
  research shelf of unqueued work; `sessions/` holds imported Claude Code
  session plans).
- Research and roadmaps: `corpus/research/`, including the private Release 1
  bar in `2026-07-release-research.md` sections 4 to 6, the commercial
  roadmap `2026-08-12-commercial-release-roadmap.md`, and its Fly execution
  amendment `2026-08-20-fly-execution-migration-plan.md`.
- Working notes, postmortems, runbooks, and decisions: `corpus/notes/`.
- Reviews: `corpus/reviews/`.

Only Ideas present in the graph are queued work.
