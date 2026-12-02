---
title: Agent OS improvement landscape — 2026-09-21 delta
source: Anthropic platform and Claude Code docs, MCP blog, web search; primary pages read 2026-09-21
fetched: 2026-09-21
reverify: 60
topics: verification, compaction, governance, routing, quotas, sandboxes, command authorization, MCP, review load
kind: research
corpus_status: current
applies: planning, review, execution
paths: agentos/policy.py, agentos/routing.py, agentos/engine_quota.py, agentos/execution_contract.py, docs/SECURITY_THREAT_MODEL.md
---

# Agent OS improvement landscape — 2026-09-21 delta

Refresh of the [2026-09-11 sweep](2026-09-11-agentos-improvement-landscape.md).
That note is not edited. This one records only what moved in the 14 days to
2026-09-21.

## Decision summary

1. A vendor now sells the compaction boundary to the caller. The Messages API
   on-demand compaction returns a signed summary block, lets the caller choose
   when to compact, and keeps a verbatim tail. Future idea 11 gains a real arm.
2. The September containment defects are parser defects, not sandbox defects.
   Five command-authorization bypasses shipped fixes in five days. The
   side-channel checklist in future idea 17 needs one more line.
3. Nothing changed the wedge, and no proposal survived the duplicate check.
   This is an evidence refresh, not a new direction.

## Method and its limit this week

Primary pages were read on 2026-09-21 for every number kept below.

The material limit: this environment's network policy blocked most primary
sources. `arxiv.org`, `github.blog`, `openai.com`, `cursor.com`, `metr.org`,
`faros.ai`, CVE databases, and every security-research host tested were
refused by the egress proxy. Reachable and used: `platform.claude.com`,
`code.claude.com`, `docs.claude.com`, `blog.modelcontextprotocol.io`. Web
search ran for every theme in the skill's list and is recorded below as
discovery only.

So this refresh verified one vendor's surface well and could not verify
anyone else's. No number from an unreachable page entered
`corpus/harness/`. The leads that matter are in the watch list, marked.

The live graph was not reachable either: `tools/mcpcall.py` fails in this
container on a missing dependency (`httpx`), as it did on 2026-09-11. The
duplicate check ran against the dormant shelf, the corpus, and the queued-Idea
lists recorded in the 2026-08-25 and 2026-09-08 notes. Recheck live Idea heads
before promoting anything.

## Verified findings by theme

### Context governance: the compaction boundary became a caller's choice

The Messages API added on-demand compaction on 2026-09-14 under beta header
`compact-2026-09-04`. The caller sends a top-level `compaction` parameter on a
request of its choosing. The response is a single signed `compaction` block
and no reply. That block then replaces the messages it summarizes; leaving the
originals in front of it is a 400 error. The vendor names three consequences:
the caller decides when to compact, the summary can be generated in the
background while the conversation continues on full history, and recent turns
can be kept word for word after the summary with their thinking still valid on
models with preserved thinking. The summarizer must be sent the same `system`
prompt and `tools`. Claude API only, not Bedrock or Google Cloud. `compaction`
and `context_management` cannot be combined on one request.
[Compaction docs](https://platform.claude.com/docs/en/build-with-claude/compaction) ·
[release notes](https://platform.claude.com/docs/en/release-notes/overview)

Inference, stated as one: this is the first vendor mechanism that puts the
compaction boundary in the control plane instead of the engine, and a verbatim
tail is the retention that the Compaction Cliff result says typed retention
buys. It is not losslessness. Everything before the tail is still summarized
by a model, so the Governance Decay question is untouched for that span. What
changed is who decides when the cut happens and what survives it exactly.

Three shipped Claude Code defects are the same mechanism seen from below
([changelog](https://code.claude.com/docs/en/changelog)):

- 2.1.274 (2026-09-17): an active `/goal` was lost when resuming a session
  that had compacted, and hook-driven sessions with an active `/goal` ended
  with "Prompt is too long" instead of compacting again.
- 2.1.269 (2026-09-11): the git status the model was told after a compaction
  was the one from session start, not the current one.
- 2.1.273 (2026-09-15): `x-claude-code-compaction` and
  `x-claude-code-context-compacted` gateway headers, opt-in with
  `CLAUDE_CODE_GATEWAY_HINT_HEADERS=1`.

A standing objective and the world state both survived compaction incorrectly
in shipped builds. That is the Governance Decay mechanism arriving as ordinary
bug reports rather than as a paper, which is the strongest evidence available
that it is not a laboratory artifact. The headers matter for a different
reason: compaction is now observable from outside the engine, which is what a
control plane needs to measure violation before and after.

### Containment: the parser is the side channel

Claude Code shipped five command-authorization fixes in five days. 2.1.271
(2026-09-14) fixed four at once: permission checks missed a file read after an
option the checker did not recognize; skipped files a wildcard expanded to
when the wildcard sat inside a pattern or option value (`grep -v dir/* file`);
allowed shell variable declaration flags to misrepresent the command being
run; and let two directory changes, a subshell, or a `cd` + git chain skip the
prompt under `permissions.blockReadsOutsideWorkingDirectories` in bypass and
auto mode. 2.1.277 (2026-09-18) fixed a `sandbox.excludedCommands` glob that
exempted an entire compound Bash command when only one part matched.
[Changelog](https://code.claude.com/docs/en/changelog)

This is the same class as CVE-2026-22708, where Cursor's allowlist skipped
shell built-ins. The 2026-09-11 note said isolation fails at the side channel
rather than the primitive. September narrows it: the side channel is the
parser that decides whether a rule applies at all. A rule engine that cannot
parse a compound command as the shell will run it is not a boundary, however
sound the sandbox beneath it is.

Two hardening changes in the same window:

- 2.1.271 added per-command `allowed_domains` to Bash, PowerShell and Monitor
  in auto mode with sandboxing: a command's hosts are reviewed with it and
  opened for it alone, other hosts refused. This is the shape that would have
  constrained the package-proxy SSRF in the OpenAI/Hugging Face incident.
- 2.1.275 (2026-09-17) fetches npm-sourced plugins with `npm pack
  --ignore-scripts` and verifies integrity, so install scripts no longer run.

And one new untrusted channel named by a vendor: 2.1.277 frames a subagent's
result to the main agent under a header marking it as subagent output, so text
in that result cannot pass as the session's own instructions. It also strips
invisible Unicode formatting and tag characters from a prompt and shows the
cleaned prompt before sending. Agent-to-agent output is an injection channel,
and the corpus's untrusted-input list should say so.

### Verification: the harness itself reported a false green

2.1.275 (2026-09-17) fixed sandboxed Bash commands on Linux reporting exit
code 0 for failed commands when the shell is zsh. 2.1.268 (2026-09-10) fixed
sandbox instructions that over-stated confinement: no unenforced path lists
when filesystem isolation is off, and strict mode no longer claimed commands
can never run unsandboxed.
[Changelog](https://code.claude.com/docs/en/changelog)

The Agent OS contract already says not to infer a verdict from displayed or
piped output and to use the actual child exit status. This is the case where
the exit status was the thing that lied, for one sandbox and shell
combination, in shipped builds. The contract's rule is right and incomplete:
the lane that reports the status is itself an artifact that can fail, and
nothing in the current proof path would notice. A periodic known-failure
canary in the proof lane is the cheap answer.

### Routing and quotas

2.1.273 (2026-09-15) added opt-in gateway hint headers:
`x-claude-code-request-class`, `x-claude-code-agent-type`,
`x-claude-code-prev-tool-durations`, plus the two compaction headers above.
2.1.278 (2026-09-19) moved auto mode to a server-side classifier by default
for Claude API and Enterprise users, which does not charge for classifier
overhead, with an `Auto mode server` row in `/status`.

A vendor is now exposing request class, agent identity and prior tool
durations to the layer that routes. That is close to the per-dimension
information the ACRouter result says static routers lack, and it arrives as
observation rather than as a classifier. It does not change the 2026-09-11
no-build call on prompt-only classifiers; it strengthens it.

On quotas, the Claude Code costs page (read 2026-09-21) states that on Teams
and Enterprise each member's Claude Code usage draws on a per-seat allowance
resetting on a rolling five-hour window and a weekly window, shared with
Claude chat and Cowork, sized by seat tier. A session or weekly limit is
shared across all models, so `/model` cannot restore access; a model-family
limit can. 2.1.271 (2026-09-14) made dynamic workflows pause on a usage limit
and continue automatically when it resets instead of dropping the affected
agents.
[Costs docs](https://code.claude.com/docs/en/costs)

Search sources agree the 2026-09-14 change was +25% on the pre-boost weekly
baseline with the temporary 50% boost ending 2026-09-13, a 17% cut from the
boosted level — the figure already in the corpus. They also say the separate
Opus weekly limit was removed on 2026-09-14. That removal could not be
confirmed on a vendor page from this environment and is recorded as
unverified.

### Review load

The GitHub changelog could not be fetched. Nothing in `corpus/harness/`
changed for GitHub, and those rows were not re-read.

What is verifiable is one vendor's review bot hitting its own scale limits.
2.1.274 (2026-09-17) fixed pull requests with more than 100 Claude reviews
getting a full re-review on every clean base merge instead of the lighter
merge-focused review, and changed `/code-review` to use leaner inline prompts
for models with no tuned settings instead of spawning many review subagents.
2.1.273 (2026-09-15) stopped empty or content-identical pushes being
re-reviewed on repositories whose owner or name contains a capital letter.

Observation, not a study: a review bot on a long-lived PR re-reads the whole
diff unless something decides the push changed nothing, and deciding that is a
gate concern. Agent OS's exact-commit review identity already answers it by
construction.

### Instruction files

2.1.277 (2026-09-18) added AGENTS.md support: in a project with no CLAUDE.md,
Claude Code reads AGENTS.md. 2.1.271 (2026-09-14) added `omitClaudeMd` to
agent frontmatter and `--agents` JSON, letting custom and plugin subagents run
without user, project and local CLAUDE.md files while managed policy files
still load.

The split is the useful part. Instruction files became opt-out per subagent;
managed policy did not. That is the 2026-09-11 no-build call — do not make
instruction files carry authority — implemented by the vendor.

### MCP

`blog.modelcontextprotocol.io` had no post after 2026-08-22 (the roadmap) when
read on 2026-09-21. No specification change this window. Claude Code 2.1.274
(2026-09-17) moved Bedrock, Vertex, Foundry and telemetry-disabled installs to
the v2 MCP client and MCP 2026-07-28 negotiation by default, which completes
that rollout.

## Gap-map rows that moved

| Row | Movement |
|---|---|
| Constraint pinning through engine compaction | A caller-controlled, signed compaction block with a verbatim tail now exists on the Claude API, and compaction is observable at the gateway. The measurement Agent OS lacked is now cheap. |
| Side-channel containment | Sharpened. The recurring defect is the command-authorization parser, not the sandbox. Per-command egress allowlisting is the shape to copy. |
| Router information | A vendor emits request class, agent type and prior tool durations at the gateway. Confirms recording per-dimension outcomes; still no reason to build a classifier. |
| Sealed verification environment | Unchanged, but a new failure mode: the harness's own reported exit status can be wrong. |

No other row moved.

## Proposals that survived the duplicate check

None. Nothing this week meets the standard of naming a module, being absent
from the shelf and the recorded queue, and having two independent sources.

The nearest candidate was a command-authorization parser conformance check.
It is not filed separately because future idea 17 already carries the
side-channel checklist, and the new evidence sharpens that brief rather than
opening a new one. The evidence update on 17 proposes one added checklist
line.

## Evidence updates appended

- [11 Lossless context-policy lab](../plans/future-ideas/11-lossless-context-policy-lab.md)
- [12 Trajectory-gated model escalation](../plans/future-ideas/12-trajectory-gated-model-escalation.md)
- [17 Tool-descriptor pinning and side-channel audit](../plans/future-ideas/17-tool-descriptor-pinning-and-side-channel-audit.md)

## No-build calls, unchanged

Every no-build call in the 2026-09-11 note still holds. Two are now stronger:
do not build a prompt-only classifier router (a vendor moved its own
classifier server-side and started emitting observations instead), and do not
make instruction files carry authority (a vendor made them opt-out per
subagent while keeping managed policy loaded).

## Watch list

Carried forward from 2026-09-11, all still open: SWE-Bench Pro Verified score
drops, Terminal-Bench anti-hack results, Codex Guardian compaction checks,
Cursor Projects billing, OpenAI Agents API pricing.

Added this week, all unverified and needing a primary page when egress allows:

- A reported "week of sandbox escapes" disclosure set naming Cursor
  (CVE-2026-48124, workspace-controlled hook config running commands outside
  the sandbox, patched 3.0.0) and a Codex CLI allowlist bypass via `git show`
  (GHSA-v4xv-rqh3-w9mc, patched 0.95.0). If accurate, this is the strongest
  corroboration yet of the parser-defect reading above. Verify before citing.
- A reported GitHub change letting Copilot code review run shell tools to
  validate its findings. An executable reviewer is a different object from a
  reviewer that only reads, and it would bear directly on the over-rejection
  result. Verify on the GitHub changelog.
- The reported removal of the Opus-specific weekly limit on 2026-09-14.
- Whether on-demand compaction leaves beta and reaches Bedrock or Google
  Cloud, which decides whether Agent OS could rely on it across engines.

## Environment note for the next refresh

If the next run lands in an environment with the same egress policy, the
refresh cannot meet the skill's evidence standard for any source outside
`*.claude.com` and the MCP blog. Either widen the network policy for the
routine's environment or expect a note like this one every week.

The fix is an environment setting, not a code change. In the session's title
bar, open the cloud environment menu, choose Edit, and change Network access:
either a broader access level or an allowed-domains list carrying the hosts
this sweep needs (`arxiv.org`, `github.blog`, `openai.com`, `cursor.com`,
`metr.org`, `faros.ai`, and a CVE source). Access levels are described at
https://code.claude.com/docs/en/claude-code-on-the-web.
