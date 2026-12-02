---
title: Agent OS improvement landscape — 2026-09-28 delta
source: Claude Code documentation and changelog, Anthropic launch page; read 2026-09-28
fetched: 2026-09-28
reverify: 60
topics: verification, benchmarks, compaction, governance, instruction files, memory, sandboxes, containment, routing, quotas
kind: research
corpus_status: current
applies: planning, execution, verification, review
paths: agentos/execution_contract.py, agentos/policy.py, agentos/routing.py, agentos/engine_quota.py, tools/program_bench.py, docs/SECURITY_THREAT_MODEL.md, docs/OPERATIONS.md
---

# Agent OS improvement landscape — 2026-09-28 delta

Delta against [the 2026-09-11 sweep](2026-09-11-agentos-improvement-landscape.md).
That note is not edited.

## Decision summary

One theme moved, and it moved toward Agent OS: the engine vendor now
publishes, as settings and documented limits, most of what the 2026-09-11
note had to infer about compaction, instruction files, and side channels.
Two cheap levers follow — set the engine's compaction window per lane, and
record which documented sandbox limits each Agent OS tier leaves open —
and both are smaller than the experiments already on the shelf.
Nothing here queues work, changes a production contract, or adds a brief.

## Coverage, and what this refresh could not do

This refresh ran in the cloud container, whose network policy denied every
research host except `anthropic.com`, `code.claude.com`, and
`cloud.google.com`. Denied, by direct check: `arxiv.org`, `github.blog`,
`faros.ai`, `linearb.io`, `cursor.com`, `docs.cursor.com`, `openai.com`,
`help.openai.com`, `metr.org`, `modelcontextprotocol.io`, `nvd.nist.gov`,
`cve.org`, `docs.github.com`, `huggingface.co`, `x.com`.

So every verified finding below comes from one vendor's primary pages, and
three of the five themes were not verified at all. Web search still worked,
and the leads it returned are recorded as leads. None of them supports a
recommendation here, because the evidence standard needs the page.

`tools/corpus.py doctor` does not pass on this branch, and did not pass on
`main` before these edits either: the seven vendored CLI digests under
`corpus/clis/` are 23 days old against a 14-day `reverify`. They are
verbatim `--help` output recorded from the owner's machine and cannot be
regenerated here, so this refresh left them alone.

Queued Ideas were not checked. `tools/mcpcall.py` cannot start the local
server in this container: `cryptography`'s Rust bindings abort on import.
The duplicate check below runs against the future-ideas shelf and the
2026-08-25 and 2026-09-11 notes instead.

## Verified findings

Every item was read on 2026-09-28 from the page cited.

### Compaction is an operator setting now

The Claude Code model-configuration page documents `autoCompactWindow`,
`--autocompact`, and `CLAUDE_CODE_AUTO_COMPACT_WINDOW`, each accepting 100K
to 1M tokens, and `DISABLE_COMPACT`, which turns compaction off. The default
is about 967K tokens on native-1M models and the 200K boundary on 200K
models and on Opus 4.8+ through Bedrock, Google Cloud's Agent Platform, and
Microsoft Foundry.

This changes the correction path the 2026-09-11 note recorded. That note
treated compaction as a fixed engine behavior and concluded that authority
must be re-injected from outside the context and violation measured. That
is still right for a long run. For a bounded mission it is now the second
option: size the window past the run, or disable compaction for the run and
treat a compaction inside it as a fault. Avoiding the cliff is cheaper than
surviving it.

Changelog entries in the window are consistent with compaction being
hardened rather than reworked: 2.1.282 (2026-09-24) retries on a fallback
model when the summarization request is refused, 2.1.281 (2026-09-23)
repairs a history whose earlier advisor result the API can no longer read,
and 2.1.283 (2026-09-25) makes `/context` count MCP server instructions as
their own row.

### The authority boundary failed at parsing and path spelling

Seven Claude Code releases landed in the window, 2.1.275 to 2.1.283
(2026-09-17 to 2026-09-25). The permission and sandbox fixes are one class:
the policy was right and was not applied.

- A managed `sandbox`, `permissions`, `autoMode`, `worktree`, or
  `attribution` block was ignored in its entirety when one nested value was
  invalid, and a mistyped boolean lock key such as
  `allowManagedPermissionRulesOnly` was ignored. Both now fail closed
  (2.1.282, 2.1.283).
- A permission rule containing a NUL byte was expanded into a wildcard
  match. `rm -rf "$(pwd)"` ran unprompted in auto mode and under
  `--dangerously-skip-permissions`. Permission dialogs resolved paths under
  macOS `/.vol`, `/.nofollow`, and `/.resolve`, which can reach a network
  mount, before approval (2.1.281).
- A write through a symlinked path was judged by its in-tree spelling, so
  `acceptEdits`, an allow rule, or auto mode could approve a write that
  landed outside the tree (2.1.280).
- `--setting-sources` was not forwarded to spawned sessions, so teammates,
  `/bg`, `claude agents`, and `--worktree --tmux` sessions started without
  the parent's restriction (2.1.281).
- Skills, commands, and plugin manifests pre-approved their own tools
  through `allowed-tools` under managed `allowManagedPermissionRulesOnly`
  (2.1.282).

Inference, not the vendor's claim: this is the same shape as the 2026
containment failures the last note collected. None of these is an isolation
primitive being broken. Three rules follow for Agent OS policy code — fail
closed per key rather than per block, make every spawned session inherit
the restriction, and decide on the path a write lands on rather than the
path the caller spelled.

### The vendor publishes its own side-channel list

The sandboxing and sandbox-environment pages now state the limits, which
the 2026-09-11 note had to assemble from incident reports.

- The built-in proxy allows by client-supplied hostname and does not
  inspect TLS, so code inside the sandbox can use domain fronting to reach
  hosts off the allowlist. A broad entry such as `github.com` "can create
  paths for data exfiltration."
- `allowUnixSockets` on `/var/run/docker.sock` "effectively grants access to
  the host system."
- `enableWeakerNestedSandbox`, needed to run inside Docker without
  privileged namespaces, "considerably weakens security."
- `allowAppleEvents` "removes code-execution isolation."
- The built-in Bash sandbox covers Bash, PowerShell, and Monitor commands
  and their children. File tools, MCP servers, and command hooks run
  unconstrained on the host, and the page says this is not sufficient for
  unattended runs.
- The standalone sandbox runtime wraps the whole process. It denies
  `.git/hooks`, `.git/config`, `.mcp.json`, `.claude/commands`,
  `.claude/agents`, and shell startup files at the project root, because a
  sandboxed session that can write them "can persist hooks, permission
  rules, or MCP servers that run unsandboxed the next time you launch." On
  Linux it builds that deny list once at launch, so it does not cover a
  repository the session creates later with `git init` or `git clone`.
- Without a valid settings file the runtime starts anyway with network
  blocked: "Don't take a clean start as proof your settings loaded."

The last two matter most for Agent OS. A containment tier that only
enumerates repositories present at launch is wrong for a mission that
clones. And a tier that starts cleanly is not evidence its policy loaded.

### Agent-written memory is a second instruction channel

Claude Code auto memory is on by default. The engine writes its own typed
notes into a per-repository directory that every worktree of the repository
shares, and loads the `MEMORY.md` index at the start of every conversation.
Only the index's first 200 lines or 25 KB load, whichever comes first; the
rest is dropped silently on load. The memory files are excluded from the
transcript retention sweep, so they outlive the transcripts that produced
them.

This is new for the governance entry, which covered human-written
instruction files and engine compaction but not a persistent channel the
engine writes for itself. For a mission whose result must be reproducible,
an earlier unrelated run's notes are contamination. The levers are
`autoMemoryEnabled`, `CLAUDE_CODE_DISABLE_AUTO_MEMORY=1`,
`autoMemoryDirectory`, and `--restricted`.

### Instruction files: the vendor now states the rule the papers measured

The memory page says to "target under 200 lines per CLAUDE.md file. Longer
files consume more context and reduce adherence," and that the files are
"context, not enforced configuration," naming a PreToolUse hook as the way
to block an action. A file up to 4 MiB loads in full; a larger one is
skipped.

That is the 2026-09-11 conclusion in the vendor's own words, and it gives
the operational note about instruction-file size in the structure ratchet a
number it can cite.

From 2.1.277 (2026-09-18) Claude Code reads `AGENTS.md` directly, but only
when no `CLAUDE.md` or `CLAUDE.local.md` sits at or above the working
directory. `instructionFiles` selects that default, both files together, or
`managed-only`, which loads only the organization's managed file and auto
memory. One gap worth recording: `InstructionsLoaded` hooks do not fire for
an `AGENTS.md` read through that setting, so an enforcement hook can be
silently absent on the path the engine actually loaded. `/doctor
prompt-audit` reports contradictions and stale instructions across the
instruction files, rules, skills, commands, and subagents.

### A published coding number now carries its conditions

The Claude Opus 5.5 launch page (2026-09-22) reports no SWE-bench number of
any kind. It leads on Terminal-Bench 4.0 at 66.4% at xhigh effort with a
standard error of +/-2.6 points over 5 trials per task in the Claude Code
harness, Terminal-Bench-Science 0.1 at 58.7% (+/-3.5 to 5 points, 3 trials
per task), FrontierCode v1.1 Main at 54.4%, and CursorBench 4.0 at 57.8%.
It states that a run made without fallback models counted every safeguard
intervention as a failure. Vendor claim, self-reported.

Two readings. First, the benchmark-hygiene case got easier to make: trials,
standard error, harness, and effort level are now part of a published
number, and a single-run score without them is not comparable. Agent OS
fixtures should report the same four. Second, a watch-list item resolved in
an unexpected direction — the last note was waiting on SWE-Bench Pro
Verified replication, and this vendor stopped reporting SWE-bench instead.

### Cost and quota

From 2.1.278 (2026-09-19) auto mode on the Claude API, Enterprise, Bedrock,
Vertex, Foundry, and gateways defaults to a server-side classifier that
does not charge for classifier overhead, so permission classification is no
longer a token cost on those paths. Opus 5.5 lists at $4/$20 per MTok,
$8/$40 in fast mode, with cache reads at $0.20 and writes at $5.

The 2026-09-14 Claude Code weekly-limit change could not be re-verified:
the Help Center is unreachable from this container. The figures in the
corpus entry remain the pre-announcement.

## Gap-map rows that moved

| Row | Movement | Remaining gap |
|---|---|---|
| Constraint pinning through engine compaction | Engine exposes a settable compact window and an off switch | Agent OS does not set or record a compaction policy per lane |
| Side-channel containment | Vendor published the limit list | No recorded per-tier answer to each limit; no deny-list coverage for repositories created mid-run |
| Benchmark hygiene | Vendor numbers now carry trials, standard error, harness, effort | Agent OS fixtures report none of the four |
| Instruction files carry no authority | Vendor states the size rule and the hook rule | Enforcement hook does not fire on the `AGENTS.md` path |
| Forge-native gates | Not verified; one claim in doubt | Positioning still unanswered, and now unconfirmed |
| Tool-descriptor pinning | Not verified this week | Unchanged |

One row to add: agent-written engine memory is an instruction channel that
no Agent OS lane currently declares a policy for.

## Proposals that survived the duplicate check

None. No new brief this week.

Two candidates were considered and both failed the standard. Bounding
compaction per lane is brief 11's subject, so it is an evidence update, not
a new brief. Fail-closed policy parsing with inherited restrictions rests
on one vendor's changelog, which does not meet the two-independent-sources
bar; it is an evidence update to brief 17.

Evidence updates appended to briefs 11, 12, 17, and 18.

## No-build calls

The 2026-09-11 calls stand. Two to add:

- Do not build a compaction-survival mitigation inside Agent OS before
  setting the engine's own compaction window for the lane. The cheap lever
  comes first, and it may remove the need for the expensive one.
- Do not read a vendor's single-run benchmark score as a capability tier
  signal. Without trials, standard error, harness, and effort level it is
  not comparable to the score you are comparing it against.

## Watch list

Carried forward, unchecked this week because the sources are unreachable
from this container: SWE-Bench Pro Verified replication, Terminal-Bench 4
third-party tables, Spec Kit `--require-spec`, Codex compaction checks,
Cursor and OpenAI Agents API pricing, MCP tool-list caching semantics.

New:

- Whether GitHub's 2026-09-01 Copilot approval actually counts toward
  required approvals, or only the assessment is surfaced. Search summaries
  read against the corpus entry and the page could not be fetched. This is
  the first thing to check when a fetch is possible.
- GitHub's 2026-09-18 and 2026-09-23 Copilot review changelog entries.
- Whether the Claude Code sandbox runtime leaves research preview, and
  whether its Linux deny list gains coverage for repositories created
  during a session.
- Whether auto memory stays on by default, and whether its index limit
  changes.
- CVE-2026-82533 in DeepSeek Harness, reported by search results as a
  2026-09-08 sandbox-escape disclosure. Outside this window and unverified;
  check it next week if a CVE source becomes reachable.

## Leads from search, not evidence

Recorded so next week does not re-find them. None is verified and none
supports anything above: arXiv 2609.28614 on reward hacking and oversight
of research agents; arXiv 2608.11242 on side-constraint loss under
compaction; arXiv 2608.23023 on task type in the routing gap; arXiv
2605.18859 on step-level routing evaluation; a 2026-09-25 third-party post
counting Claude Code container-sandbox CVEs; Faros figures circulating for
the share of agent PRs with no recorded review; Cursor CVE identifiers
attributed to hook execution and symlink validation.

## Refresh

Written by the weekly routine in
`.claude/skills/agentos-research-refresh/SKILL.md`. Next refresh should run
where `arxiv.org` and `github.blog` are reachable, or record the same
limitation again.
