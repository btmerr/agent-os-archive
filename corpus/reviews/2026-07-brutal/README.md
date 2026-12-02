# Agent OS v1 brutal-review task library

Status: **retired historical task archive**

This directory records a review of commit `95f8e8f8`. Its 100 task packets,
epics, roadmap, and scorecards are not current work. The live Idea graph is
the sole backlog. Do not import, queue, or execute these packets without a new
owner decision based on current code and current graph state.

This archive converts the complete repository and market review into **100 dependency-ordered task packets**. It is based on `btmerr/agent-os-v1` commit `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.

## Start here

1. Read [BRUTAL_ASSESSMENT.md](BRUTAL_ASSESSMENT.md).
2. Read [BASELINE_CAPABILITIES.md](BASELINE_CAPABILITIES.md) so hardening work does not destroy the current strengths.
3. Follow [ROADMAP.md](ROADMAP.md) rather than running the entire library concurrently.
4. Use [INDEX.md](INDEX.md) to open individual task packets.
5. Use [TRACEABILITY.md](TRACEABILITY.md) to confirm that every finding and recommendation from the review is represented.
6. Enforce [FREEZE_LIST.md](FREEZE_LIST.md) and [RELEASE_GATES.md](RELEASE_GATES.md).
7. Read [MARKET_POSITIONING.md](MARKET_POSITIONING.md) before changing product strategy or copy.

## Archive contents

- `tasks/` — 100 standalone implementation packets grouped by epic.
- `epics/` — epic summaries and exit criteria.
- `tasks.json` — complete machine-readable task records.
- `tasks.ndjson` — one task record per line for import pipelines.
- `tasks.csv` — compact task register.
- `TRACEABILITY.md` — every review finding mapped to task IDs.
- `RELEASE_GATES.md` — the seven non-negotiable public-release proofs.
- `FREEZE_LIST.md` — work to defer until the trust foundation is complete.
- `CHECKSUMS.sha256` — integrity hashes for every file in the unzipped archive.

## Task-packet discipline

Each task is deliberately bounded. The suggested paths are planning hints, not pre-authorized writable paths. The Agent OS Oracle should inspect the current repository and propose the minimal real Mission for one packet. Do not bundle unrelated tasks merely because an agent claims it can do them in one run.

## Priority model

- **P0:** stop-ship safety, authority, workflow correctness, and complete review.
- **P1:** evaluation, verifiable provenance, policy enforcement, portability, and release engineering.
- **P2:** DAG orchestration, interactive supervision, and evidence-driven intelligence.
- **P3:** team and enterprise controls after the single-user trust loop is proven.
