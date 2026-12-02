---
title: Agent OS improvement landscape — 2026-10-05 delta
source: Claude Code changelog and docs, Anthropic launch pages; read 2026-10-05
fetched: 2026-10-05
reverify: 60
topics: verification, benchmarks, compaction, governance, memory, sandboxes, containment, routing, quotas, effort
kind: research
corpus_status: historical
applies: planning, execution, verification, review
paths: agentos/execution_contract.py, agentos/policy.py, agentos/routing.py, agentos/engine_quota.py, tools/program_bench.py, docs/SECURITY_THREAT_MODEL.md, docs/OPERATIONS.md
---

# Agent OS improvement landscape — 2026-10-05 delta

Delta against [the 2026-09-28 delta](2026-09-28-agentos-improvement-landscape-delta.md)
and, behind it, [the 2026-09-11 sweep](2026-09-11-agentos-improvement-landscape.md).
Neither is edited.

## Decision summary

Last week's cheap lever is conditional, and this is the week's one real
correction: the engine's compaction window is saved per model, is capped at
the model's own context window, and a model fallback can halve it mid-run,
so sizing a window past a mission is only safe if the lane also pins the
model and treats a fallback as a fault. Second, the vendor restructured its
sandboxing page and now states which keys a cloned repository's own settings
file can and cannot widen, which makes the repository an authority input a
containment tier must rank before the clone. Third, a published effort level
is not a quality dial: the vendor reports its own model scoring *lower* at
maximum effort on a merge-readiness benchmark because a review scaffold
widened the diff. Nothing here queues work, changes a production contract,
or adds a brief.

## Coverage, and what this refresh could not do

The network policy denied every research host again. Reachable:
`anthropic.com`, `code.claude.com`. Denied by direct check, each answering
403 at CONNECT: `arxiv.org`, `github.blog`, `faros.ai`, `linearb.io`,
`cursor.com`, `docs.cursor.com`, `openai.com`, `help.openai.com`,
`developers.openai.com`, `metr.org`, `modelcontextprotocol.io`,
`nvd.nist.gov`, `cve.org`, `docs.github.com`, `docs.litellm.ai`,
`blog.vllm.ai`, `support.anthropic.com`. `WebFetch` is blocked on the same
hosts by the same policy; web search still returns summaries.

So one vendor's primary pages carry every verified finding below, and the
verification, review-load, and routing-research themes were again not
verified against their own sources. Search summaries appear only where the
text says so, and none supports a recommendation.

Two limits worth naming because they are fixable:

- `tools/corpus.py doctor` does not pass on this branch and did not pass on
  `main` before these edits. The seven vendored CLI digests under
  `corpus/clis/` are 30 days old against a 14-day `reverify`. They are
  verbatim `--help` output from the owner's machine, cannot be regenerated
  here, and were left alone.
- Queued Ideas were not checked, and the blocker is different from last
  week's. `agentos/runner/remote.py:886` puts a backslash inside an f-string
  expression, which Python 3.12 accepts and the container's Python 3.11.15
  rejects as a `SyntaxError`, so the local server cannot import. Separately,
  `tools/operator.py` shadows the stdlib `operator` module for any script run
  from `tools/`, so every tool there needs `python3 -P`. The duplicate check
  below runs against the future-ideas shelf and the three prior notes.

## Verified findings

Every item was read on 2026-10-05 from the page cited. Fifteen Claude Code
releases now sit in the two-week window, 2.1.284 to 2.1.289 (2026-09-28 to
2026-10-03) being new.

### The compaction window does not hold still

This is the correction to last week's recommendation, which was to size the
engine's window past a bounded mission or disable compaction for it. The
lever is real but narrower than it looked.

From the model-configuration page: Claude Code caps the auto-compact window
at the model's own context window, so a larger value cannot lift a 200K
hold, and it "can't detect a lower limit that the gateway or the server
behind it enforces." From the changelog: 2.1.288 changed `/autocompact` to
save a window *per model* rather than one for all; a mid-session `set_model`
switch left the new model on the built-in window until restart (2.1.285), as
did the first request after a switch (2.1.288); a model fallback can drop the
window from 1M to 200K, which the fallback notice now says (2.1.286); and
from 2.1.284 a compacted request that is still too long is compacted a
second time, keeping less of the recent conversation.

Inference, not the vendor's claim: a lane that sizes its window has not
bounded its exposure unless it also pins the model and treats a fallback or
a mid-run switch as a fault. The second compaction round also means the
retention figures in the Compaction Cliff table are a floor, not a ceiling,
for a run that reaches the limit twice.

One inconsistency to carry forward. The 2.1.286 entry gives Opus 4.7+ and
Fable a 1M window by default on Bedrock, Vertex, Foundry, and the Claude
apps gateway with no `[1m]` suffix. The model-configuration page's pinning
section says a pinned model ID without `[1m]` runs at 200K on those
providers and names only Sonnet 5 as always 1M. Both pages read the same
day. Whichever is current, the window on a third-party provider depends on
whether the model is pinned and on which variable pinned it.

### A cloned repository's settings file is an authority input

The sandboxing page was restructured in the window and now carries a table
of exactly which keys in a repository's `.claude/settings.json` Claude Code
ignores — but only while the sandbox is "admin-required", meaning
`allowUnsandboxedCommands` is false or `allowManagedDomainsOnly` is true,
set from managed settings or `--settings`. In that state it ignores a
repository's `excludedCommands`, `network.allowedDomains`, proxy ports,
socket entries, write-widening entries, and `true` values for the weakening
keys. A repository's *deny* entries and its `autoAllowBashIfSandboxed` value
still apply.

Absent that state, a repository or a developer can still turn on
`enableWeakerNestedSandbox`, `enableWeakerNetworkIsolation`,
`network.allowAllUnixSockets`, or `network.allowLocalBinding`. The
managed-only locks are `allowManagedReadPathsOnly`,
`allowManagedDomainsOnly`, and `network.strictAllowlist`. Requires 2.1.285
or later.

The same page's defaults are permissive in a way worth stating plainly: the
sandbox is off by default, and with it on a sandboxed command may read most
of the machine including `~/.ssh` and `~/.aws/credentials`, and inherits
Claude Code's environment variables, secrets included. There is no built-in
credential deny list. The boundary also excludes most of the harness — file
and web tools, command hooks, local MCP servers, plugin monitors, LSP
servers, the status line command, `apiKeyHelper`, and any process a mod
starts all "run with your full access" — and subagents share the parent's
sandbox configuration rather than getting their own.

Agent OS runs missions that clone repositories. That makes the ranking
question concrete: which scope supplies the containment policy, and is it in
force before the clone, not after.

### Two watch-list items checked and unchanged

Both from the sandbox-environments page, read 2026-10-05.

The sandbox runtime is still "a beta research preview, and its configuration
format may change as the package evolves."

Its Linux deny list is still built once at launch. New detail: it "reliably
covers the project root, makes a best-effort shallow scan for nested copies
that exist at that point" under a `mandatoryDenySearchDepth` setting, and
"does not cover anything the session creates later, such as `git init`,
`git clone`, or scaffolding." `.git/config` is denied unless
`filesystem.allowGitConfig` is set true, which is a widening lever the last
note did not record.

### The authority boundary failed the same five ways again

Six more releases did not change the class the last note identified. Grouped
by what defeated the policy rather than by release, because the grouping is
the lesson:

- **A key name or a byte.** An organization's per-tool permission ceiling
  was silently dropped for an MCP tool named `__proto__` (2.1.287). Last
  week it was a NUL byte becoming a wildcard and a mistyped lock key being
  ignored. Documented rather than fixed: an ambiguous network deny entry
  with no parseable reading blocks nothing, and `claude doctor` reports the
  spelling warning.
- **A path spelling.** `Read` deny rules did not apply to files
  @-mentioned, changed, or selected in the IDE through a symlink (2.1.289);
  rules symlinked into `.claude/rules` from outside the project skipped the
  external-imports prompt (2.1.284). Against that, 2.1.287 changed a shell
  write through a repo-committed symlink onto a sensitive file to name where
  it lands and wait for a person, and stopped whole-tool `Bash` allow rules
  from running writes to files the file tools refuse outright.
- **A command prefix.** An environment-variable prefix with an expanded
  value, `TZ="$HOME" rm -rf build` being the vendor's own example, and a
  bare variable assignment before the command, both slipped past Bash deny
  and ask rules under sandbox auto-allow (2.1.289). This is the
  CVE-2026-22708 shape — a poisoned environment behind an allowlisted
  command — in a second product.
- **The checker not running.** The PowerShell permission check skipped deny
  and ask rules, and cached that failure for later checks, when its command
  parser failed to start, for example on a machine out of memory (2.1.285).
  Until 2.1.288, `PreToolUse` and `PermissionRequest` hooks were skipped
  when matching them failed or the tool input would not serialize to JSON;
  the call is now blocked instead. A hook is the mechanism the vendor's own
  memory page names as the way to enforce what an instruction file cannot.
- **Who inherits the restriction.** Plugins from marketplaces, claude.ai,
  and npm still pre-approved their own tools through `allowed-tools` under
  managed `allowManagedPermissionRulesOnly` after the 2.1.282 fix; only
  plugins from an official or vouched-for source keep that pre-approval now
  (2.1.284).

Secret redaction fails the same way, and this is new for the corpus: a
credential value appeared in MCP error messages when "Bearer" or "Basic"
preceded its key name, a secret whose key name held a zero-width space
survived redaction, and a URL password containing `@` was only partly
redacted (2.1.285, 2.1.286). Redaction that matches on key names is not a
containment boundary.

Inference: three rules from the last note stand, and two are added. Fail
closed when the checker itself cannot run, not only when a key is invalid.
And do not count a redaction pass as the reason a transcript is safe to
retain.

### Plugins are a second descriptor channel

A user-installed plugin could rewrite the descriptions of an
organization-managed MCP server's sign-in tools, fixed in 2.1.289. Read with
the sandboxing page's statement that a process a mod starts runs outside the
sandbox, the descriptor channel is writable from inside the harness and not
only by the server. Brief 17's pin has to cover that direction too.

### More effort scored worse on merge readiness

Claude Sonnet 5.5 shipped 2026-09-28 at Sonnet 5's price, $2/$10 per MTok
with cache reads at $0.20 and writes at $2.50, reporting Terminal-Bench 4.0
at 70.6% against Opus 5.5's 66.4% and Sonnet 5's 10.3%, and 30%+ faster
generation. The vendor's own caveat is that Opus 5.5 "remains clearly
stronger at complex, open-ended work requiring sustained judgment."

The load-bearing part is footnote 2. Sonnet 5.5 scores *lower* on
FrontierCode at Max effort than at Xhigh, and the vendor's stated mechanism
is that at Max it more often ran Claude Code's code-review skill, which
splits the review across many subagents, and in two cases Cognition examined
this produced a timeout or edits beyond the task's scope. FrontierCode
"evaluates whether a code change could be merged without human edits. It
penalizes out-of-scope changes, even if they are high-quality or helpful."
Vendor claim, self-reported, two examined cases.

Two readings. Effort is a routing rung but not a monotone one, so an
escalation ladder that adds effort has to re-check the result against the
same gate rather than assume the higher setting is better. And scope
discipline is measurable in merge readiness: the Agent OS rule that a change
carries no unrelated cleanup now has a benchmark-shaped argument behind it,
produced by the vendor measuring its own harness.

### Reporting conditions are not a trend yet

Last week's reading was that trial count, standard error, harness, and
effort level are now part of a published coding number. The Sonnet 5.5 page
six days later reports effort level only — no trial count and no standard
error anywhere — and its GDPval-AA, AA-Briefcase, and Chartography rows are
third-party runs with disclosed caveats, one a pre-release deployment bug
affecting structured outputs. It reports no SWE-bench number either, which
does hold the earlier observation.

Corrected reading: those four conditions are what a published number *can*
carry, not what it reliably does. That strengthens rather than weakens the
case for Agent OS fixtures reporting all four, because a reader cannot
assume them from the source.

### Quota facts, verified from a reachable page

The 2026-09-14 weekly-limit change is still unverified three weeks on; the
Help Center is unreachable. The cost docs gave three facts instead.

A subscription usage window is shared across all models, so `/model` cannot
restore access to it, while a model-specific Opus or Sonnet limit leaves the
other family usable. Team and Enterprise seats draw on a per-seat allowance
with both a rolling five-hour and a weekly window, shared with Claude chat
and Cowork and sized by seat tier. And a local quota reading is partial and
can be stale: `/usage` figures come from the local machine's session history
and exclude other devices and claude.ai, and when the usage endpoint is rate
limited it shows the last snapshot from up to 60 minutes ago, labelled
`Showing last-known usage`.

That last one matters for `agentos/engine_quota.py`: a meter read can be an
hour old and silently so.

Also new: an `allowedProviders` managed setting limits which API providers a
machine may use (2.1.285).

## Gap-map rows that moved

| Row | Movement | Remaining gap |
|---|---|---|
| Constraint pinning through engine compaction | Window is per model, capped at the model's context window, and shrinkable by a fallback | A lane that sizes a window must also pin the model; Agent OS records neither |
| Side-channel containment | Vendor states which repository settings keys it ignores, and when | No ranking of settings scopes for a mission that clones; no recorded per-tier answer |
| Repository as authority input | New row | Nothing declares which scope supplies containment policy before a clone |
| Benchmark hygiene | Reporting conditions did not hold across two pages six days apart | Agent OS fixtures still report none of the four |
| Instruction files carry no authority | The named enforcement hook could itself be skipped; now blocked | No check that the enforcement path fired |
| Agent-written engine memory | Default is per environment, off in self-hosted; memory is machine-local | No lane declares a memory policy |
| Tool-descriptor pinning | Descriptor channel is writable from inside the harness | Pin does not cover the harness-side writer |
| Effort as a routing rung | Vendor reports non-monotonic effort on merge readiness | Escalation ladder has no scope-adherence check |
| Forge-native gates | Resolved in substance by search summary; page still unread | Positioning answer unchanged |

## Proposals that survived the duplicate check

None. No new brief this week.

One candidate was strong and still failed the standard: **repository-supplied
settings as an untrusted authority input**, covering the settings-scope
ranking a mission must fix before it clones, the `autoMemoryDirectory` a
repository can choose, and the rules a repository can symlink in from
outside. It names the module it would change (`agentos/policy.py` and the
containment tier), and it is not on the shelf — brief 17 pins tool
descriptors and audits side channels, which is adjacent but not this. It
fails on sources: everything above comes from one vendor's pages. The Cursor
sandbox-escape CVEs that would make the second source are not fetchable from
here. File it next week if a CVE record or a second vendor's documentation
becomes reachable.

Evidence updates appended to briefs 11, 12, 17, and 18.

## No-build calls

The 2026-09-11 and 2026-09-28 calls stand. Two to add:

- Do not size an engine compaction window for a lane without also pinning
  the lane's model. The window is per model, capped by the model, and a
  fallback can halve it; an unpinned lane has a setting, not a bound.
- Do not treat a higher effort level as a safer setting for a change that
  has to be merged. The vendor's own measurement has it widening the diff
  and lowering the score.

## Watch list

Carried forward, unchecked because the sources are unreachable: SWE-Bench
Pro Verified replication, Terminal-Bench 4 third-party tables, Spec Kit
`--require-spec`, Codex compaction checks, Cursor and OpenAI Agents API
pricing, MCP tool-list caching semantics, Faros and LinearB 2027 reports.

Resolved this week: the sandbox runtime is still a research preview; its
Linux deny list still does not cover repositories created during a session;
auto memory's default is per environment rather than simply on. The GitHub
Copilot approval question is resolved in substance by search summary and the
corpus wording stands, but the page is still unread.

New:

- Which of the two third-party context-window statements is current, the
  2.1.286 changelog entry or the model-configuration pinning section.
- Whether GitHub's 2026-09-18 review overview really reports the effort
  level it used, and whether the 2026-09-23 enterprise default effort
  setting exists as search summaries describe. If both hold, the
  out-of-scope finding applies to the forge's own reviewer.
- CATCH (arXiv:2609.39533, reported 2026-10-02) on a controllable testbed
  for reward hacking in coding RL. In window, unverifiable here.
- Whether `network.tlsTerminate` grows content filtering, which the page
  calls "an active area of development."
- CVE-2026-82533 in DeepSeek Harness, still unverified from last week.

## Leads from search, not evidence

Recorded so next week does not re-find them. None is verified and none
supports anything above: CATCH (arXiv:2609.39533); BAITBENCH
(arXiv:2608.30724) on planted optional shortcuts that raise a public score
and collapse a held-out split; Hack-Verifiable Terminal Bench
(arXiv:2608.22103); SWE-Marathon (arXiv:2606.07682) on ultra-long-horizon
work; CVE-2026-50548 and CVE-2026-50549 in Cursor, reported as a
`working_directory` escape that overwrites the sandbox helper so later
commands run unsandboxed; CVE-2026-26268, reported as a Cursor sandbox
escape through writable `.git` hooks, which is the Beltdown shape; the
2026-09-18 and 2026-09-23 GitHub Copilot review changelog entries.

## Refresh

Written by the weekly routine in
`.claude/skills/agentos-research-refresh/SKILL.md`. Three refreshes running,
three blocked on the same egress policy. Either widen the environment's
allowed domains to the research hosts the skill names, or change the skill
to a one-vendor brief and stop reporting the same limitation.
