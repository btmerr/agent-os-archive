---
title: Agor collaboration and knowledge patterns
source: https://agor.live/
fetched: 2026-09-08
reverify: 60
topics: agor, collaboration, handoff, lineage, knowledge, corpus, MCP
kind: research
corpus_status: current
applies: planning, review
paths: agentos/corpus.py, agentos/library_product.py, agentos/work_product.py, agentos/mcp.py
---

# Agor collaboration and knowledge patterns

Agor describes a shared workspace for humans and agents. Its documentation is
useful product evidence, not an independent evaluation. This review read the
public site and technical guides; it did not install or test Agor.

## Session history and handoffs

[Sessions & Trees](https://agor.live/guide/sessions) distinguishes copied-context
forks, fresh-context children, and temporary side questions. Relationships remain
inspectable and completion callbacks return results to parents. The documented
fork and side-question paths are Claude-only; shared branch files do not provide
edit isolation. Callback content is not a credential grant.

Agent OS interpretation: expose existing Work revisions, related Builds, and
handoff evidence as a navigable history. Preserve provider-neutral graph state
instead of assuming provider conversation handles are portable. This suggests a
product extension, not authorization to spawn agents or change delegation rules.

## Focused knowledge retrieval

[Knowledge](https://agor.live/guide/knowledge) offers versioned Markdown,
stable document references, short search results, outlines, and section reads.
Text search is available without embeddings; semantic search is optional.

Agent OS interpretation: connect the existing tracked corpus to Library and MCP
through bounded discovery and section retrieval. Keep repository authority,
external research, and graph Memory visibly distinct. Carry source identity,
digest, freshness, and applicability when evidence is attached to Work.
Existing lexical retrieval should remain the baseline unless measured misses
justify another search method.

## Applicability limits

Multiple pages from Agor remain one vendor's evidence. Its marketing claims about
productivity and model independence are not measured Agent OS outcomes. Preserve
the accepted Work / Builds / Library navigation and Work-local Canvas; this
reference does not authorize a new global command center or spatial redesign.
