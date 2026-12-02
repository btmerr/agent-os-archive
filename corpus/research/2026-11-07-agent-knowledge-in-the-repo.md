---
title: Keeping agent knowledge in the repository — 2026-11-07 survey
source: openai.com/index/harness-engineering (through secondary summaries), code.claude.com best practices, claude.com large-codebase guidance, agents.md, arXiv 2510.21413 and 2602.14690, Backstage catalog docs, fitness-function and runbook-automation guides; read 2026-11-07
fetched: 2026-11-07
reverify: 90
topics: AGENTS.md, context files, capability registry, runbooks, fitness functions, doc freshness, generated status, operator memory
kind: research
corpus_status: current
applies: planning, execution, verification, review
paths: AGENTS.md, CLAUDE.md, docs/RULES.md, agentos/rule_registry.py, agentos/architecture_modules.json, docs/OPERATIONS.md, corpus/README.md
---

# Keeping agent knowledge in the repository

## Question

Brian asked, on 2026-11-07, how to stop forgetting how Agent OS works, what is
finished, and how to do routine operations. He asked for current practice on
managing large code bases with agents, with three constraints: rely on files in
the repository, rely on mechanical tools, and make behavior repeatable instead
of depending on an agent's memory or context.

## What current practice says

1. **Knowledge outside the repository does not exist for an agent.** OpenAI's
   harness-engineering post (February 2026) states this as its main principle.
   The team moved design documents, plans and references into a structured
   `docs/` tree because chat threads, shared documents and people's heads were
   invisible to Codex. The openai.com page refused a direct fetch on
   2026-11-07; the details here come from two summaries that reproduce it.
2. **The entry file is a map, not a manual.** The same post reports that one
   large AGENTS.md failed: it crowded out the task, went stale quickly, and
   could not be checked. They replaced it with about 100 lines that point to
   deeper documents. Anthropic's Claude Code guidance says the same for
   CLAUDE.md: keep it short, add a line only if removing it would cause
   mistakes, and move procedures into skills that load on demand.
3. **Advisory text is not enforcement.** Anthropic's guidance separates
   instructions (advisory) from hooks and deny rules (always applied). A rule
   with no exceptions belongs in code. Architecture fitness functions apply the
   same idea in CI: automated checks of structure and conventions on every
   commit, rolled out by freezing today's violations as a baseline and failing
   only new ones.
4. **Freshness is checked by machines.** OpenAI runs linters and CI jobs that
   check the knowledge base is current, cross-linked and well formed, plus a
   recurring "doc-gardening" agent that opens fix-up pull requests. Anthropic
   suggests reviewing the configuration every three to six months and giving
   one owner responsibility for it.
5. **Plans are versioned artifacts with a lifecycle.** The OpenAI layout keeps
   execution plans as active, completed and tech-debt, so finished and
   unfinished work stay visible.
6. **A catalog names what exists and who owns it.** Backstage keeps a
   machine-readable catalog file beside the code for every component, with an
   owner. It does not track delivery status; that has to be computed from other
   sources.
7. **Runbooks are code.** Current runbook practice keeps procedures in version
   control, reviews changes like code, tests them on a schedule, and turns
   repeated steps into commands, while keeping a person in the loop for risky
   steps.
8. **Evidence is thin on outcomes.** The two arXiv studies (466 and 2,853
   repositories) measure adoption of context files, not whether they improve
   results. They find AGENTS.md becoming the shared format, few repositories
   using executable skills, and no settled structure. Treat the practices above
   as convergent advice from large teams, not as measured results.

## How Agent OS compares

| Practice | Agent OS today |
| --- | --- |
| Rules as code | Strong. `agentos/rule_registry.py` lists 45 learned rules: 36 enforced, 7 partial, 2 still in memory. `docs/RULES.md` is generated and `tests/test_rule_registry.py` resolves every enforcing symbol and test. |
| Architecture as code | Strong. `agentos/architecture_modules.json` describes 638 modules with purpose and focused tests; structure ratchets and drift gates fail new violations. 155 modules still have an unknown owner. |
| Short entry map | Partial. AGENTS.md and CLAUDE.md are 143 lines each and mix rules with pointers. |
| Catalog of capabilities and their status | Missing. No file says which features exist, which are finished, and how to prove each. A 2026-11-06 audit found 16 of 46 roadmap items really done while all 46 looked closed. |
| Computed status | Missing. Status lived in a hand-kept checklist page and in Idea states that closed on any merge (fixed 2026-11-06 by requirement ledgers). |
| Runbooks | Weak. `docs/OPERATIONS.md` is 3,575 lines in one file. Many working recipes (Fly worker logins, worker stack dumps, core database queries, release-hold repair) existed only in the operator's private notes, which other agents cannot read. |
| Freshness checks | Partial. The corpus doctor checks metadata and expiry; nothing checks that a runbook still works or that a documented scheduled job still runs. The graph mart and its daily report stopped on 2026-10-09 when the macOS schedule did not move to the Fly core, and nothing noticed. |

## Decisions for Agent OS

1. Add a capability registry in the same form as the rule registry: Python
   data, a generated `docs/CAPABILITIES.md`, and a test that resolves every
   module, test, document and runbook it names. Modules not yet claimed by a
   capability are a frozen baseline that may only shrink.
2. Compute each capability's status from evidence: merged (on main), live (in
   the deployed core), verified (its live check passes), plus open
   requirements from the requirement ledger. Never type a status by hand.
3. Generate the status page from the registry and the live evidence, in place
   of the hand-kept checklist.
4. Move procedures into `docs/runbooks/`, one short file per task with when to
   use it, the steps, how to verify, and the date it last worked. Turn steps
   that repeat into `tools/operator.py` commands. A test checks the index and
   that every command a runbook names exists.
5. Keep AGENTS.md and CLAUDE.md as maps that point at the registries and
   runbooks, and convert the two remaining memory-only rules into code.
6. Restore the graph mart and its factory report on the core, with a live
   check that alarms when the report is older than 36 hours.

The plan and its progress live in
`corpus/plans/2026-11-07-repo-knowledge-system.md`.

## Sources

- OpenAI, "Harness engineering: leveraging Codex in an agent-first world",
  https://openai.com/index/harness-engineering/ (read through
  https://2ooks.github.io/knowledge-base/summaries/openai-harness-engineering.html
  and https://www.engineering.fyi/article/harness-engineering-leveraging-codex-in-an-agent-first-world)
- Anthropic, "Best practices for Claude Code",
  https://code.claude.com/docs/en/best-practices
- Anthropic, "How Claude Code works in large codebases",
  https://claude.com/resources/articles/how-claude-code-works-in-large-codebases-best-practices-and-where-to-start
- AGENTS.md format, https://agents.md/
- "Context Engineering for AI Agents in Open-Source Software",
  https://arxiv.org/abs/2510.21413
- "Harness Engineering for Agentic AI Coding Tools: An Exploratory Study",
  https://arxiv.org/abs/2602.14690
- Backstage software catalog,
  https://backstage.spotify.com/docs/portal/core-features-and-plugins/catalog.md
- Architecture fitness functions,
  https://docs.proteanhq.com/guides/architecture-fitness-functions/
- Runbook automation as code,
  https://kestra.io/resources/infrastructure/runbook-automation-tools-2026
