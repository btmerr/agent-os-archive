---
name: agentos-research-refresh
description: Weekly refresh of the Agent OS improvement-landscape research. Sweeps primary sources on verification, review load, routing and quotas, sandboxes, and context governance; verifies every load-bearing claim; updates corpus/harness/ in place; writes a new dated corpus/research note; opens one PR. Run by the cloud routine or by hand.
---

# Agent OS research refresh

The goal is a small, verified delta each week, not a new survey. Reuse the
2026-09-11 note's structure. Activity is not an outcome; a refresh with no
material change should say so in one paragraph and still update dates.

## Inputs to read first

1. The newest `corpus/research/*-agentos-improvement-landscape*.md` note. Its
   watch list and gap map are the starting questions.
2. The four files under `corpus/harness/`. Each has an `## Invalidation`
   section that says what would change the entry.
3. `corpus/plans/future-ideas/README.md` so a proposal is not re-filed.
4. The queued-Idea list, if the Agent API is reachable
   (`python3 tools/mcpcall.py list_queued_ideas '{}'`). If not reachable,
   say so in the note and check against the shelf and the last note.

## What to search

Run these as web searches, each restricted to the last 14 days. Prefer
primary pages: arXiv abstracts, vendor changelogs, engineering blogs,
GitHub changelog, CVE records. Skip aggregator listicles.

- Verification: `reward hacking coding agents`, `held-out tests coding
  agent benchmark`, `SWE-bench Pro Verified`, `Terminal-Bench 4`,
  `LLM code review false rejection`, `spec gate agent PR`.
- Review load: `Faros AI engineering report`, `LinearB AI pull requests`,
  `GitHub changelog Copilot coding agent`, `Copilot code review approve`,
  `agent pull request merge conflict study`.
- Routing and quotas: `LLM router benchmark`, `trajectory routing coding
  agents`, `Claude Code weekly limits`, `Codex usage limits`, `LiteLLM
  auto router`.
- Sandboxes and containment: `coding agent sandbox escape`, `Claude Code
  sandbox CVE`, `Cursor CVE`, `MCP supply chain`, `MCP specification`.
- Context governance: `context compaction safety constraints`, `AGENTS.md
  study`, `agent skills empirical`, `prompt injection coding agent`.
- Market: `Cursor changelog`, `Codex changelog`, `Claude Code changelog`,
  `Anthropic Managed Agents release notes`, `OpenAI Agents API`,
  `agent orchestrator worktree launch`.

If the Grok CLI is available on the machine (it is not in the cloud
routine), one sweep per theme with live X search adds practitioner leads.
X posts are discovery only and never support a recommendation.

## Evidence standard

- Fetch the primary page for every number you keep. Record the date the
  page was read.
- Mark vendor telemetry as the vendor's claim. Mark leaderboard numbers with
  harness, date, and private-test policy.
- Separate observation, source claim, inference, and recommendation.
- A proposal survives only if it names an Agent OS module or contract it
  would change, is not on the shelf or in the queue, and has at least two
  independent sources.

## What to write

1. **Update `corpus/harness/*.md` in place.** Add new dated facts under the
   right heading, remove facts a newer source supersedes, and bump
   `fetched:` in the frontmatter. Keep each file a bounded digest; the
   corpus packet limit is 4,800 characters across four chunks, so headings
   must stay short and sections self-contained.
2. **Write `corpus/research/YYYY-MM-DD-agentos-improvement-landscape-delta.md`**
   with frontmatter (`title`, `source`, `fetched`, `reverify: 60`,
   `topics`, `kind: research`, `corpus_status: current`, `applies`,
   `paths`). Sections: decision summary (three lines), what changed since
   the last note, verified findings by theme, gap-map rows that moved,
   proposals that survived the duplicate check, no-build calls, watch list.
   Do not edit older notes.
3. **Append an `## Evidence update YYYY-MM-DD`** to any future-ideas brief
   whose evidence moved. File a new brief only for a proposal that survived
   the standard above, and add it to `corpus/plans/future-ideas/README.md`.

## Checks before opening the PR

```bash
python3 tools/corpus.py build
python3 tools/corpus.py doctor
git diff --check
```

The doctor must pass. If it reports an expired vendored source unrelated to
this refresh, say so in the PR body and do not touch it.

## Delivery

Commit on a branch named `research/refresh-YYYY-MM-DD` and open one pull
request against `main` titled `Research refresh YYYY-MM-DD`. The PR body
lists: sources verified, corpus files changed, new or updated briefs, and
any claim that could not be verified. Do not merge. Do not queue Ideas or
change any production contract.
