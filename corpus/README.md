---
title: The corpus — the single home for Agent OS meta-knowledge
source: repo
fetched: 2026-07-30
topics: corpus, index, contract
---

# The corpus — the single home for Agent OS meta-knowledge

Everything freeform that Agent OS knows about itself lives here: working
notes, postmortems, runbooks, decisions, plans, research, reviews, retired
design material, vendored tool references, and the designer corpus. One
tracked tree, one index, one retrieval surface for every agent (Codex,
Claude, Grok, Kimi, Muse, OpenCode, the operator Brain, and future engines)
and for the humans operating them.

Two things deliberately do not live here:

- **Release-facing reference documentation** stays in `docs/` (the Agent API
  and MCP contracts, the threat model, invariants, operations, cost model,
  claim lexicon, positioning, glossary, prose style, and the design system
  with its proof artifacts). Those files are test-gated and are indexed by
  the corpus as `authority`.
- **Work.** The append-only graph is the only queue and status authority. An
  idea that is approved to be built is a queued Idea node, never a Markdown
  file. See `docs/BACKLOG.md`.

The corpus is a retrieval surface, not a second authority store. Code,
tests, and the graph outrank anything written here; a note describes what
was observed or decided at the time it was written.

## Layout

| Tree | Holds | Default kind |
| --- | --- | --- |
| `notes/` | dated working notes, postmortems, runbooks, decision records, trial reports, the historical operating context | historical |
| `plans/` | plans and proposals; `plans/future-ideas/` is the research shelf of unqueued work; `plans/sessions/` holds imported Claude Code session plans | research |
| `research/` | research, roadmaps, audits, and external-source syntheses; dated `YYYY-MM-DD-*` names set the fetched date and a 90-day revalidation cadence | research |
| `reviews/` | independent and adversarial reviews, including the checksummed 2026-07 brutal review | historical |
| `design/` | the designer corpus (`design/ipad/`), design audits (`design/audits/`), and retired design material (`design/retired/`) | research; audits and retired are historical |
| `harness/` | distilled evidence on running coding agents under a control plane: verification and reward hacking, review load and forge gates, routing, quotas and sandboxes, context governance and injection; refreshed weekly by `.claude/skills/agentos-research-refresh/SKILL.md` | research |
| `clis/` | vendored engine CLI references, refreshed by `tools/vendor_cli_docs.py` | procedure |
| `TOOLBOOK.md`, `brain-doctrine.md` | working recipes for the design tools; the guarded Brain doctrine | procedure; authority |

Kinds and status can be overridden per file in frontmatter (`kind:`,
`corpus_status:`). The 2026-07 brutal review tree is frozen: its
`CHECKSUMS.sha256` covers the content, so files there are moved, never
edited.

## Using it

Retrieval is conditional: known defects, accepted parity, routine work, and
work already settled by repository authority skip it. Search remains the
human inspection surface:

    python3 tools/corpus.py search "pencil hover" -k 8 [--scope design]
    python3 tools/corpus.py packet --category design --material \
      --stage planning --goal "the decision at hand"
    python3 tools/corpus.py shadow <the same request arguments>
    python3 tools/corpus.py eval
    python3 tools/corpus.py build
    python3 tools/corpus.py doctor

On Brian's Mac, install the daily tracked-source rebuild and freshness check:

    python3 tools/install-corpus-refresh.py

To index current main rather than one checkout's commit, give the job a
dedicated clean checkout and `--follow-main`. Before each run it fetches
`origin main` and moves that checkout to it. It refuses a checkout with local
changes. Since 2026-11-05 the job uses the detached worktree at
`~/.local/state/agent-os-v1/corpus-checkout`:

    python3 tools/install-corpus-refresh.py --follow-main \
      --checkout ~/.local/state/agent-os-v1/corpus-checkout

The LaunchAgent writes `corpus-refresh.log` and
`corpus-refresh.error.log` beneath the Agent OS state-root `logs/` directory.
It never rewrites or commits external source documents. Refresh expired CLI
references explicitly with `python3 tools/vendor_cli_docs.py`, review the
diff, and commit it.

Whenever an engine pin in `containers/worker/Dockerfile` changes, re-vendor
from the corresponding built Fly worker image with
`python3 tools/vendor_cli_docs.py --image <ref>`, review the diff, and commit
it. Use `--check --image <ref>` to compare without writing. Captures record
the image reference and in-image version; engines absent from that image
stay untouched. Runs without `--image` skip image-pinned captures.

The index covers `corpus/`, `docs/`, and tracked `.claude/skills/`. Despite
that historical directory name, the skills are model-neutral corpus sources.
The gitignored `.agents/skills/` tree is a machine-local skill mirror and is
never indexed, so an owner checkout and clean deployment clone produce
identical packets. User-scope skills are not indexed.

The source manifest and every document/chunk carry content digests. Search and
packet commands attempt one locked, atomic rebuild when the index is missing or
source-stale; failure is explicit and leaves the previous readable index intact.
Model-facing packets contain at most four source-diverse chunks and 4,800
characters. They never merge corpus evidence with graph Memory or prior art.
Only Git-tracked Markdown is eligible; ignored and untracked local files cannot
change an index or packet.

## Adding to it

Put new material in the tree that matches what it is. A dated note is
`notes/YYYY-MM-DD-<slug>.md`. A plan is `plans/YYYY-MM-DD-<slug>.md`.
Research is `research/YYYY-MM-DD-<slug>.md`. Do not create a new top-level
tree or a Markdown task list; work goes to the graph.

Every externally sourced corpus file carries frontmatter:

    ---
    title: <human title>
    source: <where this came from — URL, tool, agent>
    fetched: YYYY-MM-DD
    reverify: <positive integer days>
    topics: comma, separated, tags
    ---

Optional retrieval metadata is comma-separated and validated:

    kind: authority|procedure|research|incident|historical
    corpus_status: current|historical|superseded
    applies: planning, execution, failure_recovery, verification, review
    paths: agentos/service.py, apps/ios
    signals: stable.error_code, tool-name
    supersedes: corpus/older-entry.md

Path-based defaults cover the repo-authored trees so hundreds of files do
not need mechanical frontmatter. Files in `notes/`, `plans/`, `research/`,
and `reviews/` take a revalidation cadence only from a dated research
filename or an explicit `reverify:`; every other `corpus/` file with a
non-repo `source:` is vendored material on the 90-day default. The doctor
command fails on expired current procedure, authority, or incident
documents, invalid metadata, source/index drift, schema drift, broken
bounds, or an unreadable index. Expired current research and any other
expired current kind is reported as a `stale:` warning and does not fail
the doctor; historical and superseded documents skip staleness entirely.
It also reports physical duplicates and ignored divergent local skill
mirrors as warnings.
Existing nuanced `status:` qualifications remain visible in packets;
`corpus_status:` alone controls the typed current/historical/superseded
filter.

Distilled beats raw. Incident capsules contain the observed failure,
applicability signals, current correction path, invalidation condition, and
source links—never a transcript. Add one only when repeated evaluation misses
show that existing bounded chunks cannot answer the question. A zero-hit packet
is not evidence that the corpus has no relevant knowledge.
