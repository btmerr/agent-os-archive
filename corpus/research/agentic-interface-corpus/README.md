---
title: Agentic-interface corpus — vendored copy and provenance
source: https://github.com/btmerr/agentic-interface-corpus at commit 3306b0b1e3653f4a93e0b58c5176544346100f0e
fetched: 2026-11-04
reverify: 60
topics: agentic-interface-corpus, provenance, agent interfaces, supervision, approval, harness UX
kind: research
corpus_status: current
applies: planning, review
---

# Agentic-interface corpus (vendored copy)

Brian's weekday briefs on agentic and AI interfaces for coding harnesses:
supervision surfaces, approval, plans, traces, interrupts, and evidence. The
copy holds 40 briefs from 2026-09-07 to 2026-11-04 and the index of 247 items.

## Provenance

| Field | Value |
| --- | --- |
| Source | https://github.com/btmerr/agentic-interface-corpus |
| Commit | `3306b0b1e3653f4a93e0b58c5176544346100f0e`, committed 2026-11-04T16:00:01Z, "Brief update 2026-11-04: sync corpus items and archives" |
| Copied | 2026-11-04 (US Pacific), 2026-11-05 UTC, at Brian's request |
| Licence | The source repository has no licence file. It is Brian's own public repository. The briefs cite and briefly quote third-party papers, posts, and release notes; those words stay their authors' work. |
| Copied files | `briefs/*.md`, `INDEX.md`, and `schema.md` below a corpus front-matter header. The text is unchanged except that Markdown line breaks written as two trailing spaces are written as a trailing backslash, which renders the same and passes `git diff --check`. |
| Not copied | `items.jsonl` (the upstream source of truth), `corpus.db`, and `scripts/`. Read them in the source repository. |

The upstream README records one limit. The briefs from 2026-09-15 to
2026-09-24 were rebuilt from memory-log summaries and primary URLs, because
the transcript snapshot ended on 2026-09-14. Those brief files say so.

## How Agent OS uses it

Search it like the rest of the corpus:

    python3 tools/corpus.py search "approval expiry" -k 8

Two earlier documents read this corpus against Agent OS:
`corpus/notes/2026-10-12-agentic-interface-corpus-review.md` (at upstream
commit 75f6728) and `corpus/plans/2026-10-12-interface-corpus-p2-p3-backlog.md`.

## How to refresh

The upstream repository gains a brief every weekday. To refresh this copy:

1. Clone the source repository and record the new commit SHA and date.
2. Copy `briefs/*.md`, `INDEX.md`, and `schema.md` over the files here. Put
   the same front-matter header on each file, with the new commit in
   `source:` and the copy date in `fetched:`.
3. Update the commit row above.
4. Run `python3 tools/corpus.py build` and `python3 tools/corpus.py doctor`.
