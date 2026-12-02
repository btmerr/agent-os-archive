---
title: Agent OS improvement landscape — 2026-10-12 delta
source: Claude Code docs and changelog, Claude Platform docs, Anthropic launch pages, Claude help centre, MCP specification repository; read 2026-10-12
fetched: 2026-10-12
reverify: 60
topics: verification, benchmarks, compaction, governance, instruction files, memory, sandboxes, containment, routing, quotas, MCP
kind: research
corpus_status: current
applies: planning, execution, verification, review
paths: agentos/execution_contract.py, agentos/policy.py, agentos/routing.py, agentos/engine_quota.py, agentos/spec_gate.py, tools/program_bench.py, docs/SECURITY_THREAT_MODEL.md, docs/OPERATIONS.md
---

# Agent OS improvement landscape — 2026-10-12 delta

Delta against [the 2026-09-28 note](2026-09-28-agentos-improvement-landscape-delta.md).
That note is not edited.

## Decision summary

Coverage improved and two cheap levers came with it. Set `onFailure: "block"`
on any Agent OS hook that is meant to be a gate, because the engine
documents that a failing or stalled hook otherwise lets the action through.
And keep load-bearing rules out of path-scoped and nested instruction files,
because the engine now publishes which context survives compaction and those
files do not. One earlier reading is corrected: published benchmark numbers
did not start carrying their conditions, one page did.

## Coverage, and what this refresh could not do

More is reachable than last week. Verified from primary pages: the Claude
Code changelog through the public repository, the Claude Code docs on
`code.claude.com`, the Claude Platform docs on `platform.claude.com`, three
model launch pages on `anthropic.com`, the Claude help centre on
`support.claude.com`, and the MCP specification repository on GitHub.

Still denied by the container's network policy, by direct check: `arxiv.org`,
`github.blog`, `faros.ai`, `linearb.io`, `cursor.com`, `openai.com`,
`help.openai.com`, `metr.org`, `modelcontextprotocol.io`, `nvd.nist.gov`,
`cve.org`, `docs.github.com`, `huggingface.co`, and the security blogs that
carry this month's agent-sandbox research. `api.github.com` answers only for
repositories attached to the session, so GitHub release notes are out of
reach even where the repository's files are not. Three consequences: no arXiv
entry was re-checked for a third week, the review-load telemetry rows are
unverified for a third week, and no CVE record was read.

Two corrections to the last note's account of the tooling. `tools/corpus.py`
and `tools/mcpcall.py` do run here, with `python3 -P`; without it the
repository's own `tools/operator.py` shadows the standard library's
`operator` module and every run dies in a circular import. That was not a
broken container. `tools/mcpcall.py` still cannot reach the Agent API,
because `httpx` is absent from this container, so queued Ideas were not
checked again. The duplicate check below runs against the future-ideas shelf
and the 2026-09-11 and 2026-09-28 notes.

`python3 -P tools/corpus.py doctor` does not pass on this branch and did not
pass on `main` before these edits. The seven vendored CLI digests under
`corpus/clis/` are 37 days old against a 14-day `reverify`, up from 23 days
last week. They are verbatim `--help` output recorded from the owner's
machine, cannot be regenerated here, and are outside this refresh's writable
paths, so they were left alone.

## Verified findings

Every item below was read on 2026-10-12 from the page cited.

### A published number carries fewer conditions, not more

Three launch pages landed in three weeks and none reports SWE-bench: Opus
5.5 (2026-09-22), Sonnet 5.5 (2026-09-28), Haiku 5.5 (2026-10-07).

Only the first reports its conditions. Opus 5.5 gives Terminal-Bench 4.0 at
66.4% with a standard error of +/-2.6 points, names the public leaderboard's
5 trials per task in the Claude Code harness, and reproduces that
leaderboard's Opus 5 score of 51.8% at 52.3%, "within noise". Sonnet 5.5
gives Terminal-Bench 4.0 at 70.6%, FrontierCode 1.1 Main at 46.2% at Max
effort and CursorBench 4.0 at 55.5%, with no trial count and no standard
error. Haiku 5.5 gives Terminal-Bench 4.0 at 39.2% and FrontierCode 1.1 Main
at 46.4%, also with neither.

The 2026-09-28 note read the Opus page as the vendor adopting a reporting
standard. Two later pages show that it is a property of the page. The four
conditions stay an Agent OS fixture rule; they are not something a published
number can be assumed to include. One number on the Haiku table makes the
same point from the other side: Haiku 4.5 scores 0.0% on Terminal-Bench 4.0.
A score is a property of a model and a harness together.

### More effort can mean a worse merge

The Sonnet 5.5 page states the model scores lower at Max effort than at
Xhigh on FrontierCode, which "evaluates whether a code change could be
merged without human edits" and penalizes out-of-scope changes. The stated
reason: at Max it more often ran the harness's code-review skill, which
splits the review across many subagents, and in two cases the benchmark's
operator examined, that produced a timeout or edits beyond the task's scope.
Vendor claim.

This is the first vendor-published case where more reasoning and more review
fan-out lowered a merge-readiness score. It is evidence for the Agent OS
rule that scope is part of the outcome, and a caution for any escalation
ladder that treats a higher rung as strictly better.

### The vendor ships the separate grader, and the executor sees the rubric

Managed Agents (beta) take an outcome with a required markdown rubric and
provision a grader for it. The grader "uses a separate context window to
avoid being influenced by the main agent's implementation choices", scores
each criterion, and hands its explanation back to the agent for the next
iteration.

Separate-context verification is becoming a platform feature, so it is no
longer the differentiator. What Agent OS holds that this does not is a
criterion held back from the executor and a binding record of what was
accepted. The product story should say that, not "we use a second model".

### One vendor's PR reviewer refuses to gate, on purpose

Anthropic's Code Review for pull requests states that findings "don't
approve or block your PR" and that its check run "always completes with a
neutral conclusion so it never blocks merging through branch protection
rules", including when a review fails or times out. Gating is handed to the
operator: the last line of the check run's Details text is machine-readable,
for example `{"normal": 2, "nit": 1, "pre_existing": 0}`, for a workflow to
parse.

Two engine fixes in the window changed which copy of the rules a review
obeys. Reviews read a `CLAUDE.md` that the pull request edits from the base
branch (2.1.292), and no longer skip a large one in that case (2.1.296).
`REVIEW.md` "reaches every finding and verification agent directly", so
repo-specific checks land more reliably there than in a long `CLAUDE.md`.

So the forge-gate question now has two published answers to position
against: one vendor declines to gate and hands the operator the counts,
while GitHub's reviewer can count toward required approvals when an
administrator allows it. The GitHub side is still unread.

### The engine publishes what survives compaction

Project-root `CLAUDE.md`, unscoped rules, auto memory and a plan-mode plan
are re-injected from disk. Up to five recently modified files Claude read
are re-read, and one over 5,000 tokens returns as a path reference without
content. Invoked skill bodies are re-injected but capped at 5,000 tokens per
skill and 25,000 in total, oldest dropped first, truncated from the end.

Two rows decide where authority can live. A rule with `paths:` frontmatter
and a nested `CLAUDE.md` load into message history on first touch, so
compaction summarizes them away; the page's own advice is to drop the
frontmatter or move the rule to the project-root file. And context a hook
added earlier is "summarized with the rest of the conversation" — only a
SessionStart hook matching the `compact` source runs again. That hook is the
documented re-injection point, which is the mechanism the 2026-06 Governance
Decay result asks for.

The window also shows compaction failing in ways that are not summary loss.
Claude treated its own pre-compaction actions as done afterwards and
retracted finished work (2.1.293). Scheduled tasks stopped coming back on
resume after a compaction (2.1.290). A compaction summary that repeated a
`/name` let Claude invoke a skill reserved for the user (2.1.292). A cloud
session restarted mid-compaction lost the earlier conversation (2.1.287).
The summary is an instruction channel in its own right.

The window is also finer-grained now: `/autocompact 500k` saves per model
under `modelSettings` from 2.1.288, and a subagent carries its own
`autoCompactWindow` in frontmatter from 2.1.296.

### The named enforcement path was fail-open

The memory docs name a `PreToolUse` hook as the way to block an action
regardless of what the model decides. The hooks page states what that hook
does when it breaks: on most events "when a hook fails or times out, Claude
Code still carries out the action, so a policy hook with a wrong path or a
crashing script lets everything through", and a timed-out hook does not
block the call, so "don't count on a stalled hook to act as a gate". From
2.1.295 (2026-10-08), `onFailure: "block"` on a `command` or `http` hook
makes a failure deny the action. The default is still `"continue"`.

This is the week's cheapest lever and the one with the clearest Agent OS
reading: a gate that is silent when it breaks is not a gate. Any Agent OS
hook that enforces a boundary should set it, and a mistyped hook path should
be a startup fault rather than a quiet pass.

Two load paths were failing quietly as well. Path-scoped rules and nested
`CLAUDE.md` files did not load when Claude viewed a file with `cat`, `head`,
`sed -n` or `grep` in Bash instead of the Read tool (fixed 2.1.293), and a
transcript line for a nested file that is not loaded arrived only in
2.1.292.

### Authority still fails at the key, the source and the spelling

Twenty-one releases from 2.1.275 to 2.1.296 (2026-09-17 to 2026-10-09) are
one class: the policy was right and was not applied. The 2026-09-28 to
2026-10-09 window adds three shapes to the ones the last note recorded.

The key is not the policy: per-tool permission ceilings were dropped for an
MCP tool named `__proto__` (2.1.287); deny and ask rules missed a command
named by a variable prefix on `declare` or `export` (2.1.290), and a nested
part of a compound command under a user-installed mod's approval (2.1.289).

The settings source is attackable: a tampered on-disk cache of
server-managed settings could switch off or unseat the built-in policy
plugin while a settings fetch failed, and could make a personal plugin count
as organization-managed (2.1.292, 2.1.295). When the operating system denies
reading managed settings, the engine warns and starts without that file's
policies (2.1.285).

Reads leak on the spelling too: `Read` deny rules missed files @-mentioned
through a symlink (2.1.289), pasted image paths (2.1.290), and reads from
network (UNC) paths under a `PreToolUse` approval or auto mode, which the
vendor labelled Security (2.1.292). Sandbox auto-allow approved `rg` and
`git grep` whose arguments the shell would still expand (2.1.290), and a
short form of a `git clone` option inherited a `git *` sandbox exemption.

### The sandbox deny list is partly dynamic now

The sandboxing page describes protected paths as four groups anchored on the
working directory and the directories above it, and adds two mid-session
behaviours: a symlink that appears at a protected settings file's path is
followed from the next command, and on Linux and WSL2 the sandbox deletes a
top-level `HEAD` file or `objects` or `refs` directory that appears while a
sandboxed command runs. No `allowWrite` entry or `Edit` allow rule lifts the
protection.

The last note recorded the Linux list as built once at launch. The page as
written today is narrower than that claim in one direction and wider in
another, and this refresh cannot diff it against the 2026-09-28 version, so
the difference is not attributed. What matters for Agent OS is unchanged and
now precise: the groups are anchored on the working directory, so a
repository a mission clones into a subdirectory mid-run is still not covered
by the list as written. The standalone sandbox runtime is still a "beta
research preview".

### Cost, quota and the new price boundary

Prices verified on the platform pricing page: Opus 5.5 at $4/$20 per MTok
($8/$40 fast mode, cache read $0.20), Sonnet 5.5 at $2/$10 with cache reads
cut to $0.10 on 2026-10-07, Haiku 5.5 at $0.10/$0.50 for prompts up to
100,000 tokens and $0.50/$2.50 over that.

That threshold is new as a mechanism, not just a number. A request whose
prompt passes 100,000 tokens pays the higher prices, each request is priced
on its own, and cache reads and writes count toward the threshold. US-only
`inference_geo` adds 1.1x on every category, including the over-threshold
prices. A lane that lets a conversation grow past the boundary changes its
own unit cost, which ties a routing choice to the compaction policy for the
first time. The tokenizer changed too: Haiku 5.5 "uses slightly more tokens
per task" than Haiku 4.5, so token counts are not comparable across
generations.

Effort is now a published rung. Both launch pages plot score against cost
per task at Low, Med, High, Xhigh and Max; the vendor claims Sonnet 5.5 at
Low or Medium effort beats Sonnet 5's best score for about a tenth of the
cost per task. Claude Code defaults to Medium and the Claude Platform to
High. The help centre adds that usage depends on the conversation, the
features used, the model "and the effort level you've selected", so effort
meters subscription quota as well as spend.

The help centre is reachable this week and publishes no numeric weekly
figure. Paid plans carry a five-hour session limit and a weekly limit, Max
adds a separate weekly Fable limit, the pool is shared across claude.ai,
Claude Code, Desktop and the IDE extensions, and Team limits are per member.
With usage credits enabled, hitting a limit switches requests to
pay-as-you-go at standard API rates until the monthly spend limit or the
balance runs out. A monthly API credit for Max and Team subscribers was
announced on 2026-10-07. The 2026-09-14 rise of 25% and the end of the 50%
boost therefore stay announced figures only: the live pages describe the
structure, not the size.

One Agent OS-side fact follows from the prices above, checked in the
repository on 2026-10-12. The newest version in `agentos/rate_card.json` is
dated 2026-08-28 and its Claude models stop at `claude-sonnet-5` and
`claude-opus-5`, with no Haiku row at all. So the routing ledger prices
Claude runs at the previous generation's rates while the engines run the new
one, and it cannot express Haiku 5.5's two price bands. The file is outside
this refresh's writable paths; the correction is a small, bounded change for
a mission, not research.

Managed Agents enforce a budget the same way Agent OS would want to: the
platform prices a session at public list rates, stops issuing new model
requests at the cap, lets the in-flight request finish so the final cost
lands a fraction past the budget, and leaves the session idle rather than
terminating it, resuming if the budget is raised.

### MCP: pinning stays a client property

The specification version is unchanged at 2026-07-28. The specification
repository added a local-server security guide on 2026-10-05 that states
tool names and descriptions arrive at runtime and "the model reads them as
instructions — an injection surface that install-time review does not
cover", recommends clients that record tool definitions on first approval
and re-prompt when they change, and says plainly: "The protocol does not
require this."

SEP-2127, Server Cards, merged on 2026-10-06 with status Final. It charters
public, cacheable, indexable metadata at `<streamable-http-url>/server-card`
for discovery before a connection. Cards and the live `server/discover` result
"SHOULD remain aligned", and a client "SHOULD prefer the live values" if
they disagree. A second descriptor source that may legitimately disagree
with the first means a pin has to name which source it pinned.

Descriptor budgets grew: the cap on descriptions sent up front and on server
instructions went from 2,048 to 4,096 characters (2.1.296) and to 16,384
through tool search (2.1.295). Until 2.1.289 a user-installed plugin could
rewrite the descriptions of an organization-managed server's sign-in tools.

## Gap-map rows that moved

| Row | Movement | Remaining gap |
|---|---|---|
| Constraint pinning through engine compaction | Vendor publishes the survival table and names the SessionStart `compact` hook as the re-injection point | No compaction-window setting appears in `agentos/`, `tools/`, or `.claude/`, and no lane declares a rule-placement policy |
| Instruction files carry no authority | The enforcement hook is documented as fail-open unless `onFailure: "block"` is set | `onFailure` appears nowhere in the repository, so no Agent OS hook fails closed |
| Benchmark hygiene | Two later launch pages dropped trials and standard error; effort shown to be non-monotonic | Agent OS fixtures still report none of the four conditions |
| Side-channel containment | Deny list documented with two mid-session behaviours; runtime still beta | No per-tier answer recorded; a repository cloned mid-run is still outside the documented groups |
| Forge-native gates | One vendor's reviewer documented as never blocking; gating handed to operator CI | GitHub's approval semantics still unread; positioning text not written |
| Tool-descriptor pinning | Spec guide endorses pinning and states the protocol does not require it; Server Cards add a second source | Agent OS pins nothing, and would have to name the source it pins |
| Routing and cost | Price boundary at 100,000 prompt tokens; effort curves published; effort meters quota | `agentos/rate_card.json` stops at Sonnet 5 and Opus 5 and has no Haiku row; the ledger keys outcomes by engine and model, not by effort or prompt-length band |
| Agent-written engine memory | Auto memory documented off by default in self-hosted environments; over-limit index now errors on write | No auto-memory setting appears in the repository, so each lane inherits its host's default |

## Proposals that survived the duplicate check

None. No new brief this week.

Six candidates were considered against the shelf and the last two notes, and
all six are evidence updates to existing briefs rather than new work.
Fail-closed gate hooks and descriptor-source pinning belong to brief 17.
Rule placement against the compaction survival table is brief 11. The price
boundary and the non-monotonic effort rung are brief 12. Reporting
conditions are brief 18. The vendor grader and the held-back criterion are
briefs 14 and 15. Evidence updates were appended to briefs 11, 12, 14, 15,
17 and 18.

Queued Ideas were not checked, for the reason given above, so a proposal
that is already queued could have survived this check. Nothing here queues
work, changes a production contract, or adds a brief.

## No-build calls

The 2026-09-11 and 2026-09-28 calls stand. Four to add:

- Do not build a compaction-survival mitigation inside Agent OS before
  moving load-bearing rules to where the engine documents they are
  re-injected: the project-root file, auto memory, or a SessionStart hook on
  the `compact` source. Placement is free and the mitigation is not.
- Do not treat any hook as a gate until it sets `onFailure: "block"`, and do
  not build an Agent OS watchdog for stalled hooks before setting it.
- Do not build a cheap-tier router on list price alone. On the lowest tier
  the saving depends on whether the lane's prompt stays under 100,000
  tokens, and a long agentic conversation does not.
- Do not treat a higher effort level as strictly better in an escalation
  ladder. One vendor has published a case where its own highest setting
  scored worse on merge-readiness.

## Watch list

Carried forward, still unreachable from this container: SWE-Bench Pro
Verified replication, Terminal-Bench 4 third-party tables, Spec Kit
`--require-spec`, Codex compaction checks, Cursor and OpenAI pricing, the
2026-09-01 GitHub Copilot approval semantics, and the 2026-09-18 and
2026-09-23 Copilot review entries.

New:

- Whether `onFailure` ever defaults to `"block"`, and whether managed
  settings gain a way to require it.
- Whether the sandbox protected-path groups extend to repositories created
  during a session, and whether the sandbox runtime leaves beta.
- Whether Server Cards graduate out of the experimental extension
  repository, and whether any client pins descriptors by digest.
- Whether a later launch page returns to reporting trials and standard
  error, and whether any other model adopts prompt-length pricing.
- GitSpawn, reported in October 2026 as git config execution sinks such as
  `core.fsmonitor` running whenever a coding agent calls git, across seven
  harnesses with four unpatched at publication. The host is blocked, so this
  is a lead. It is the Beltdown pattern, and the engine's new deletion of a
  top-level `HEAD`, `objects` or `refs` that appears mid-command is
  consistent with vendors working the same ground.
- EvilGenie (arXiv:2511.21654), reported by search as finding explicit
  reward hacking by two production coding agents and only minimal benefit
  from held-out tests. If that holds on the page, it qualifies the held-out
  correction path in the verification entry, so it is the first arXiv item
  to read when the host is reachable.

## Leads from search, not evidence

Recorded so next week does not re-find them. None is verified and none
supports anything above: the GitSpawn and EvilGenie items in the watch list;
CVE-2026-82533 in DeepSeek Harness, still unverified from the last note;
secondary reports that GitHub made Balanced the default Copilot review
effort on 2026-09-28 and added REST and GraphQL review requests with a
per-request effort level on 2026-10-02; no Cursor or Codex release in the
window surfaced at all.

## Refresh

Written by the weekly routine in
`.claude/skills/agentos-research-refresh/SKILL.md`. Next refresh should run
where `arxiv.org`, `github.blog`, `faros.ai` and a CVE source are reachable,
or record the same limitation a fourth time. Use `python3 -P` for the
repository's tools.
