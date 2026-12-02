---
title: Agent OS improvement landscape — 2026-09-14 delta
source: Claude Code docs and changelog, Claude platform release notes, MCP blog; search discovery unverified
fetched: 2026-09-14
reverify: 60
topics: containment, sandboxes, permissions, compaction, quotas, forge gates, verification
kind: research
corpus_status: current
applies: planning, execution, review
paths: agentos/policy.py, agentos/engine_quota.py, agentos/runner/remote.py, docs/SECURITY_THREAT_MODEL.md
---

# Agent OS improvement landscape — 2026-09-14 delta

Delta against the [2026-09-11 sweep](2026-09-11-agentos-improvement-landscape.md).
That note is not edited.

## Decision summary

1. Containment moved, and it moved the way the last note predicted. Anthropic
   now documents in its own pages that the sandbox is not a complete
   isolation boundary, names domain fronting, Unix sockets and command
   carve-outs as the gaps, and ships a model-initiated hatch out of the
   sandbox. The side-channel reading is no longer an inference.
2. A deny rule evaluated over shell text is not a boundary. Claude Code fixed
   five separate bypasses of that class in twelve days. CVE-2026-22708 was an
   instance of a pattern, not a competitor's mistake.
3. Nothing verifiable moved on verification, review load or routing. The
   sweep's reach was badly limited this week; see the next section before
   treating any silence here as evidence.

No proposal survived the duplicate check. No new brief was filed.

## Material limitation of this refresh

The refresh environment's egress policy blocked almost every primary source
the skill asks for. Reachable and fetched: `code.claude.com`,
`platform.claude.com`, `blog.modelcontextprotocol.io`. Blocked at the proxy:
`arxiv.org`, `github.blog`, `cursor.com`, `www.faros.ai`, `metr.org`,
`nvd.nist.gov`, `www.cve.org`, `huggingface.co`, `openai.com`,
`docs.cursor.com`, `vllm.ai`, `docs.litellm.ai`, `www.tbench.ai`,
`snorkel.ai`, `support.anthropic.com`, `linearb.io`, `openreview.net`.

So this delta is one vendor deep. Search summaries surfaced leads on other
themes; none could be taken to a primary page, and none is recorded as a
fact. Anything below marked *unverified* is a lead for the next refresh, not
support for a decision.

The Agent API was also unreachable: `python3 tools/mcpcall.py
list_queued_ideas '{}'` fails on import in this container, so the duplicate
check ran against the dormant shelf and the 2026-09-11 and 2026-08-25 notes.
Recheck live Idea heads before promoting anything.

## Verified findings

### Containment: the vendor documents its own seams

Claude Code's sandboxing page (read 2026-09-14) states that "sandboxing
reduces risk but is not a complete isolation boundary" and enumerates:

- **TLS-blind allowlisting.** The built-in proxy admits a connection on the
  client-supplied hostname and does not inspect TLS by default, so sandboxed
  code can reach hosts outside the allowlist by domain fronting. A broad
  entry such as `github.com` is named as an exfiltration path. TLS-aware
  isolation is described as an active area of development.
- **A model-initiated escape hatch.** On a sandbox violation the agent may
  retry with `dangerouslyDisableSandbox`. The retry runs outside the sandbox
  through the normal permission flow; in auto mode a classifier decides.
  `allowUnsandboxedCommands: false` removes the hatch.
- **Unix sockets carry host authority.** `/var/run/docker.sock` is the
  worked example of an `allowUnixSockets` entry that hands over the host.
- **Carve-outs.** `excludedCommands` runs outside the sandbox, and the docs
  recommend it for Go CLIs (`gh`, `gcloud`, `terraform`) that fail TLS
  verification under Seatbelt.
- Filesystem and network isolation hold only together; widening one can undo
  the other.

The same week, auto mode gained a **Containment Escape** rule (2.1.257,
2026-09-01): cloud metadata-credential fetches, egress evasion and
cross-tenant reach are no longer auto-approved unless the environment marks
them expected. Those are the three steps the OpenAI/Hugging Face incident
chained. A classifier is now the thing asked to catch them.

### Permission rules are evaded by shell syntax

Between 2026-09-01 and 2026-09-12 the Claude Code changelog records fixes for
rules that looked enforced and were not: a `Bash(tee:*)` allow rule covering
`tee` destinations outside the working directories; permission rules with
parentheses in the path dropped as invalid and ignored by the Bash sandbox,
leaving "read-only" folders writable; command substitution hidden in a zsh
`REPORTTIME`, `REPORTMEMORY` or `DIRSTACKSIZE` assignment auto-approved, and
an arithmetic assignment such as `OPTIND=1/0` likewise; `Read()` deny rules
missing files passed as option values (`--ignore-revs-file=.env`, `-f.env`,
`@file`) and `cd DIR && cat FILE` compounds; deny rules on symlinked
directories not applying when the path was given by its real location.

Five bypasses, one class. The rule text was correct every time; the parser
disagreed about what the command touched.

### Policy loading and plugins

- Claude Code now refuses to start, naming the source, when managed settings,
  a drop-in, an MDM plist or an HKLM value cannot be parsed. Before 2.1.259
  (2026-09-02) an unparseable policy silently went unenforced.
- Repository settings are not authority: credential `mask` entries,
  `network.tlsTerminate` and `allowPlaintextInject` are honoured only from
  user settings, managed settings or `--settings`, and ignored in a repo's
  `.claude/settings.json`.
- Plugin fixes in the window: symlinked component paths reading outside the
  plugin directory (2.1.257), a backslash bypassing the containment check on
  macOS and Linux (2.1.265, 2.1.267), extracted archives readable by other
  local users and keeping world-writable bits (2.1.269).

### Quotas: two limit classes, not one

From the Claude Code cost docs (read 2026-09-14): a session or weekly limit
is seat-based and shared across all models, so `/model` does not restore
access; an Opus or Sonnet limit is model-family scoped and switching families
does keep working. Seat plans meter a rolling 5-hour window and a weekly
window together, the allowance is shared with Claude chat and Cowork, and its
size follows seat tier. `autoContinueAtUsageLimit` lets a session wait for the
reset and resume by itself (v2.1.234+). Subscription prompt-cache lifetime is
one hour and drops to five minutes once a session draws on usage credits.

The 2026-09-14 weekly-limit change itself could not be re-verified: the
Anthropic Help Center was blocked. It takes effect today.

### Pinning as a vendor feature

`ant` CLI 1.30.0 (2026-09-03) adds `ant apply`, which creates and updates
agents, environments, skills, memory stores and deployments from files and
writes a `claude-lock.json` lockfile to commit. Declarative, version-pinned
agent configuration is the same move as digest-pinning a tool descriptor.

### Verified negative: MCP

The MCP blog has published nothing since the 2026-08-22 roadmap post. The
2026-07-28 specification is still current, and tool descriptions remain
untrusted by spec.

## Unverified leads for the next refresh

Each was surfaced by search and could not be taken to a primary page.

- **GitHub Agent Merge** (reported 2026-09-10, public preview): an agent that
  keeps working a PR after the code is written, resolving review threads,
  failed required checks and merge conflicts in a repeating loop until the PR
  is mergeable. If it holds, the forge automates drive-to-green, not just
  review. This is the most important thing to verify next week.
- GitHub scheduled recurring agent tasks; a semantic router between local,
  cloud and compound models in Copilot experimental.
- Terminal-Bench 4.0 (66 tasks, hacker-fixer hardening loop, 2026-09-11
  snapshot).
- Codex: an indexed web-search mode allowing live search while restricting
  page access to server-approved URLs, and configurable rollout token budgets
  that abort a turn when exhausted. Both are sealed-channel controls worth a
  look.
- Several 2026 CVE claims against coding-agent sandboxes with numbers that do
  not reconcile with the 2026-09-11 note's Cursor entry. Do not cite until
  read at NVD or the vendor advisory.

## Gap-map rows that moved

| Row | Movement |
|---|---|
| Side-channel containment | Vendor now documents the gaps. The checklist gains the unsandboxed retry hatch, TLS-blind allowlisting, Unix sockets, and excluded commands. |
| Tool-descriptor pinning | A vendor ships a lockfile for agent configuration. The shape is validated; Agent OS still has no per-mission descriptor pin. |
| Constraint pinning through compaction | No movement. Vendor compaction work in the window was mechanical, not retention. Assume the Compaction Cliff numbers hold. |
| Forge-native gates | Possibly moved a long way. Blocked on verification. |

Every other row is unchanged.

## Proposals

None survived. The strongest candidate, requiring strict sandbox mode and an
audited carve-out list for any engine Agent OS drives, belongs inside future
idea 17, which already owns the side-channel audit. It is filed there as an
evidence update rather than as a new brief.

## Deliberate no-build calls

The 2026-09-11 calls stand. One is now better supported: do not pick a
sandbox by primitive alone, because the vendor of the primitive says so in
its own documentation. One is worth restating: do not build a permission
layer that reasons about shell text, because five bypasses in twelve days
show what that costs.

## Watch list

- GitHub Agent Merge: read the changelog entry and decide whether positioning
  needs a paragraph on forge-automated drive-to-green.
- Claude Code weekly limits after 2026-09-14, at the Help Center.
- Whether strict sandbox mode or TLS-terminating network isolation becomes a
  default.
- Codex indexed web-search mode as a sealed-verification control.
- Terminal-Bench 4.0 and SWE-Bench Pro Verified replicated tables.
- Egress reach of the refresh environment. If it stays this narrow, the
  weekly refresh cannot meet the skill's evidence standard, and the routine
  should be run somewhere with wider access or scoped to the vendors it can
  actually read.
