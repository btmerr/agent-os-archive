---
title: Agent OS improvement landscape — 2026-11-02 delta
source: Claude Code docs and changelog, Claude Platform pricing, Anthropic news index, Claude help centre, MCP specification and ext-skills repositories, CVE Project records; read 2026-11-02
fetched: 2026-11-02
reverify: 60
topics: verification, benchmarks, compaction, governance, telemetry, instruction files, skills, sandboxes, containment, routing, quotas, MCP, conformance
kind: research
corpus_status: current
applies: planning, execution, verification, review
paths: agentos/execution_contract.py, agentos/policy.py, agentos/routing.py, agentos/engine_quota.py, agentos/monitor_registry.py, agentos/spec_gate.py, agentos/runner/sandbox.py, agentos/runner/linux_sandbox.py, docs/SECURITY_THREAT_MODEL.md, docs/OPERATIONS.md
---

# Agent OS improvement landscape — 2026-11-02 delta

Delta against [the 2026-10-26 note](2026-10-26-agentos-improvement-landscape-delta.md).
That note is not edited.

## Decision summary

Do not build on `claude_code.safety_event`: the engine stopped sending it on
2026-10-27, six days after it shipped, and the docs still describe it. Treat a
worktree lane as the containment case that needs checking, because the sandbox
grants a linked worktree writes to the main repository's shared `.git`, and
until 2026-10-30 it gave a `claude -p --resume` worktree no protection at all.
And stop citing SEP-2640 as the live skills requirement: the text moved to the
`ext-skills` repository at Beta stage, where it can change on maintainer
approval, and no host Agent OS runs on implements it.

## Coverage, and what this refresh could not do

Reachable and read today: the Claude Code docs on `code.claude.com`,
including the dated docs changelog, and — new this week — the same pages'
`.md` sources and the `llms.txt` index, which is how the settings reference,
sandboxing, hooks, monitoring, context-window, permissions, memory and Code
Review pages were read as text rather than as a JavaScript bundle; the
`anthropics/claude-code` `CHANGELOG.md` on `raw.githubusercontent.com`; the
Claude Platform pricing page; the Anthropic news index; the Claude help
centre's usage-limits article; the MCP specification repository and the new
`modelcontextprotocol/ext-skills` repository; and CVE records from the CVE
Project's raw JSON.

Still denied by the container's network policy, by direct check on both the
HTTPS proxy and the fetch tool: `arxiv.org` (a fifth week, so no arXiv entry
has been re-checked since 2026-09-11), `github.blog` and `docs.github.com`,
`faros.ai`, `linearb.io`, `cursor.com`, `openai.com`, `metr.org`,
`modelcontextprotocol.io`, `nvd.nist.gov`, `cve.org`, `huggingface.co`, and
the sandbox vendors' pages. The review-load telemetry rows are therefore
unverified for a fifth week, and the 2026-09-01 GitHub Copilot approval
semantics are still unread. The GitHub API is reachable only for this
session's own repository, so a merge date in another repository cannot be
dated; SEP status and creation dates below are the pages' own.

The queued-Idea check failed earlier than last week: `tools/mcpcall.py` could
not import `httpx` on either Python on this container, and
`AGENTOS_AGENT_TOKEN` is not set, so the call could not have authenticated in
any case. No credential was sought or set. The duplicate check below runs
against the future-ideas shelf and the 2026-09-11, 2026-09-28, 2026-10-12 and
2026-10-26 notes, so a proposal already in the live queue could survive it.

`tools/corpus.py doctor` does not pass on this branch and did not pass on
`main` before these edits: 30 staleness errors, up from 20 a week ago, all in
files outside this refresh's writable paths — the seven vendored CLI digests
under `corpus/clis/` (58 days against a 14-day `reverify`), `corpus/TOOLBOOK.md`,
nine iPad design documents, three 2026-09-24 plans, and eight 2026-09-30 to
2026-10-14 research notes. They were left alone.

## What changed since the last note

Six Claude Code releases landed, 2.1.311 to 2.1.316 (2026-10-26 to
2026-10-31), dated from the docs changelog. The window's substance is
concentrated in three places: one telemetry withdrawal, a group of compaction
and containment changes that touch exactly the lane shape Agent OS runs, and a
governance move in MCP that changes which document an Agent OS claim should
cite. No model launch page appeared; the Anthropic news index's items in the
window are an S-1 filing, drug development, a GSA agreement and an AI for
Science expansion. Prices did not move.

## Verified findings by theme

Every item was read on 2026-11-02 from the page or record cited.

### The enforcement telemetry was withdrawn

`claude_code.safety_event` was added in 2.1.307 (2026-10-21) and removed in
2.1.312 (2026-10-27): "Changed Claude Code to stop sending the
`claude_code.safety_event` OpenTelemetry event". Nothing in 2.1.313 to 2.1.316
restores it. The monitoring page still documents the event in full, with
`category`, `decision`, `reason_code`, `rule_source`, `tool_use_id` and the
note "Requires Claude Code v2.1.307 or later", so documentation and engine
disagree and the documentation is the stale one.

The cost is precise, and the same page states it. `tool_decision.source`
reports `config` for every automatic decision and "doesn't indicate which of
these sources matched. To find which one refused a call, look for the Safety
event with the same `tool_use_id` and read its `category` and `rule_source`."
With no safety event, the vendor's own documented method for attributing a
refusal to a rule or a settings file is unavailable from the stream.

What survives is `tool_decision`: `decision`, `tool_name`, `tool_use_id`,
`tool_source`, `request_id` (2.1.310), `classifier_verdict` and
`permission_mode` (2.1.301), and `classifier_category` under
`OTEL_LOG_TOOL_DETAILS=1`. One documented detail helps an unattended lane: in
"Agent SDK or non-interactive `-p` sessions" a call matching a deny rule in
personal settings reports `source: "user_reject"` rather than `config`, and a
saved allow rule reports `user_permanent` or `user_temporary` — so a `-p` run
can still separate a personal-settings deny from the rest. That is weaker
than `rule_source` and it is all that is left.

Inference, not source claim: a week-old brief now rests on a removed stream.
Brief 19 carries the correction.

### Compaction widened, and its levers hardened

Idle compaction's published idle period moved from "about 54 minutes" to
"about an hour", and its surface list now reads interactive terminal, the VS
Code chat panel, or the desktop app's Code tab with the session on your
machine or over SSH. The changelog goes further than the page: 2.1.314 adds
idle compaction to VS Code and the desktop Code tab and makes it run "for
subscribers with telemetry turned off, and on Bedrock, Vertex, Foundry and
LLM gateways once the one-hour prompt cache is on", so the feature-flag
condition the settings page still lists no longer holds everywhere. It has not
reached headless or SDK runs. The settings page also notes that on a
200K-window model ordinary auto-compaction fires first, which means idle
compaction bites hardest on the 1M windows a long mission would pick.

Two levers moved the right way. `DISABLE_COMPACT` in a settings file or a
mod's `$.env.set` "can only turn compaction off, not back on" (2.1.311), so a
cloned repository can no longer re-enable compaction for a run — the first
engine key in this corpus whose project scope is one-way. And a PreCompact
hook's output is now cut at 10,000 characters (2.1.314), which fixed very
large output "making compaction fail or repeat".

That cap is the finding to design against. The hooks page states that
`additionalContext`, `systemMessage`, `initialUserMessage` and plain stdout are
"capped at 10,000 characters", that over the limit the engine saves the output
to a file and passes "the file path and a preview of up to the first 2,000
characters", that "Claude Code doesn't ask Claude to read the file", and that
this cap "has no setting or environment variable to raise it". The one
documented way to re-inject authority after compaction — a SessionStart hook
on the `compact` source — therefore carries at most 10,000 characters Claude is
guaranteed to read. Authority has to be indexed to fit.

Four compaction defects in the window move the hazard from the summary's
content to the act of replacement: a conversation could be replaced with no
summary at all (the engine "now usually asks for the summary once more"
— usually, 2.1.311); re-injection served "stale MEMORY.md and CLAUDE.md
content right after automatic compaction" (2.1.311), so two mechanisms the
survival table calls re-injected from disk came back from a cache; a
standard-context session over 200K tokens now "compacts the conversation and
continues" instead of stopping on "Usage credits required for 1M context"
(2.1.311), so a billing refusal rewrites context; and an unrecognized
`/model <id>` gave no warning that "auto-compact will assume a 200K context
window" (2.1.316). The survival table itself is unchanged.

### The containment gap is the worktree lane

New on the sandboxing page: "when the working directory is a linked git
worktree, the sandbox also allows writes to the main repository's shared
`.git` directory so commands such as `git commit` can update refs and the
index", with `hooks/` and `config` inside it still denied. And from the
changelog, 2.1.314 fixed "sandbox protections not applying to a worktree
entered by `claude -p --resume` or `--continue`". Non-interactive, resumed,
in an isolated worktree is the Agent OS lane exactly, so before 2026-10-30 a
resumed lane that believed it was sandboxed was not.

Three smaller containment facts. `sandbox.excludedCommands` was described
wrongly until 2.1.314: it is not "listed commands always run outside the
sandbox" but "every command in a call must match an entry", so a compound
command with one unlisted part stays sandboxed. A new all-modes write block
arrived in the changelog only — `permissions.blockWritesOutsideWorkingDirectories`
makes "Write, Edit and NotebookEdit refuse paths outside the working
directories in every permission mode" (2.1.314) — and with its documented
sibling for reads it is the first deny that covers the file tools, which run
on the host outside the sandbox. And `--restricted` sessions could upload
"files from outside the working directories when a Read allow rule covered
them" until 2.1.316.

Two CVE records, read for the first time, are the highest-rated agent sandbox
escapes this corpus holds: CVE-2026-50548 and CVE-2026-50549, both published
2026-06-25, both CVSS v4.0 9.3 critical, both in Cursor before 3.0. One lets
the agent set `working_directory` so the sandbox "include[d] writable paths
outside the intended workspace" (CWE-22). The other fails a canonicalization
check open: "when canonicalization fails it falls back to the original path
and writes without approval" (CWE-59). Both records name the same payoff,
"overwriting the cursorsandbox helper so later commands run unsandboxed",
"with no user interaction beyond a benign prompt". The agent picks the path
the sandbox then trusts, and a check that falls back to the unverified value
is the defect.

### Policy application keeps failing on sources, not rules

The window's settings-integrity changes close one path and show three more. A
verified-or-refused store arrived: "settings fetched from Anthropic's API now
apply without an approval prompt, and a stored copy that doesn't verify is
refused" (2.1.316), and the file tools now ask before editing the local copy
of server-managed settings (2.1.314). Against that:
`forceRemoteSettingsRefresh` set only in remote managed settings stopped
applying once the stored copy expired, "which let sessions start without
policy when the server could not be reached"; a settings file excluded with
`--setting-sources` "still suppl[ied] some settings, such as auto mode rules
and saved permission consents" (both 2.1.314); and a managed `autoMode.allow`
list without `"$defaults"` got the built-in exceptions back from a host app's
`--settings` or a first rule added in `/permissions` (2.1.316).

Hook coverage moved too. The documented concurrency limit is still 12 prompt
or agent hooks; the changelog raised it to "at most 24 at a time per session,
sub-agents included, plus at most 12 that have waited longer than their
event's timeout" (2.1.312). Three hooks that did not fire or did not block
were fixed: PowerShell hooks not blocking on exit code 2 after a type cast,
`param`, `using` or an attribute (2.1.316); hooks matching Bash not running on
shell commands started by the Monitor tool (2.1.314); and `Monitor(tail *)`
conditions now matching as `Bash(tail *)` does (2.1.314). A gate written for
Bash was not a gate for every shell the engine runs.

Two reporting defects are worth more than their size, because an Agent OS
mission reads this surface as evidence: auto mode reported a call "as blocked,
and listed it in `/permissions`, when its safety check gave no verdict", and
calls that auto mode, a deny rule or a PreToolUse hook blocked "or that
otherwise did not run" read "as if they ran in a collapsed tool group"
(2.1.314).

### MCP: the skills requirements moved, and nobody implements them

The specification version is unchanged at 2026-07-28, verified from the
repository's documentation navigation. SEP-3398 (status Accepted, Process)
proposes a six-month cadence, "generally on the last Tuesday of March and
September", and moves "the December 2026 release target" to "late March
2027"; Accepted is not Final, but it is the only published schedule, and it
means the MCP rows can be re-checked less often than the vendor rows.

The Skills extension's live text is no longer SEP-2640, whose page says
changes after finalization "are not reflected here" (PR #2640 merged
2026-09-13). It is `specification/beta/skills.mdx` in
`modelcontextprotocol/ext-skills`, maintained by the Skills Over MCP Working
Group. Every MUST recorded last week is present there, and three more are
now recorded in the corpus: hosts "MUST NOT allow MCP-served skill content to
cause host-side code execution without explicit per-skill user approval",
covering "instructions in the skill body that direct the model to invoke any
host code-execution tool", and must apply the same gate "to code-execution
tool calls issued while the model is acting on an MCP-served skill"; a
cross-origin `resources/read` must be gated per call "naming both servers";
and a disk cache must be host-writable only or re-verified by SHA-256 per
access, kept "in a location excluded from every filesystem-skill discovery
path", with its content keeping MCP origin "after host restart and after the
originating server is disconnected".

Three qualifications matter more than the new MUSTs. The extension sits at
**Beta** in the lifecycle SEP-3392 defines (Final, Process, created
2026-09-25), where extensions "iterate with Extension Maintainer approval
only, and may make breaking changes"; entering Stable needs an Extensions
Track SEP. The change vehicle is the repository's dated decision log, newest
entry 2026-10-11. And the extension client matrix shows full Skills support
only for MCPJam and the `mcpc` CLI, partial for ChatGPT, fast-agent and the
MCP Inspector, and none for Claude Code, which carries Tasks instead — so
last week's "Claude Code is prototyping this internally" has not shipped.

Inference: Agent OS cannot borrow a host's enforcement of these MUSTs. It can
borrow the vocabulary, and must record the binding itself.

### A standards body gates finalization on an executed test

SEP-2484 (Final, Process, created 2026-03-27) adds a conformance requirement
to the Accepted-to-Final transition: a Standards Track SEP that changes
observable protocol behaviour cannot reach Final until "a conformance scenario
covering its normative requirements" is merged into the conformance
repository. Its motivation is that "the specification is written in English"
and "every translation is an opportunity for drift". SEP-1730 ties SDK tiers
to the same suite, Tier 1 at a 100% pass rate and Tier 2 at 80%, and
implementations now cite passing those scenarios as evidence.

This is the Agent OS acceptance rule — a criterion no test module covers does
not pass `agentos/spec_gate.py` — reached independently by a standards body.
It is a precedent to cite in positioning, not a gap to claim, and not work.

### Routing and quotas: prices held, effort moved, one model loses fast mode

Prices are unchanged on the pricing page: Opus 5.5 $4/$20 per MTok, Sonnet
5.5 $2/$10, Haiku 5.5 $0.10/$0.50 up to 100,000 prompt tokens and $0.50/$2.50
over it, Fable 5.1 and Mythos 5.1 at $10/$50. Cache-hit multipliers are
unchanged and still per model: 0.025x on Fable 5.1 and Mythos 5.1, 0.05x on
Opus 5.5 and Sonnet 5.5, "the standard 0.1x multiplier" elsewhere. Managed
Agents still price a session-hour at $0.08.

One withdrawal: the changelog states fast mode for Opus 4.8 is "deprecated
... as of October 30, 2026", will be removed on 2026-11-30, and that after
removal "fast mode requests on Opus 4.8 return an error and do not fall back
to standard Opus 4.8" (2.1.316). The pricing page still lists Opus 5 and Opus
4.8 fast mode at $10/$50 as a research preview with no deprecation note, so
two primary pages disagree on freshness. A lane that names fast mode must name
its model and must not assume a fallback.

Quotas gained two published facts and no numbers, a third week without a
weekly figure. The weekly reset is a fixed per-account clock: "Weekly limits
reset at a fixed time each week that is assigned to your account", and "your
reset day and time stay the same regardless of when you start using Claude or
when your subscription begins", visible under Settings > Usage. And "verified
Ultra accounts don't have a five-hour limit". Effort became settable and
cappable from outside the session: `CLAUDE_CODE_SUBAGENT_EFFORT` sets subagent
effort "when nothing else names one" (2.1.316), and where an admin caps a
model's effort the engine now "lowers the effort, retries, and says which
level it uses" instead of failing "turn after turn" (2.1.314). So an
effort-keyed cost model must read the effort in force, not the one requested.
One unattended-lane defect: "Continue automatically at usage limit" could
continue "more than three times without a prompt from you when a task
restarted itself between waits (a /goal check-in, a background or scheduled
task)" (2.1.314).

### Review: the vendor's verdict was not bound to a commit

Until 2.1.312 (2026-10-27) Code Review could review "an outdated commit, or
none at all, when GitHub delivered a push event late"; it "now reviews the
pull request's current commit". A review whose commit is unknown is a verdict
about unknown bytes, which is the property Agent OS asserts for its own
record. Two more: a review whose session fails to start on a transient server
fault is retried once and the check run says so, and the check run now says no
further automatic review will start when the model still cannot analyze a
change on the automatic retry (both 2.1.311). A findings-by-severity card with
a daily chart was added to the Code Review analytics page (2.1.316). The
`REVIEW.md` base-branch rule, the severity-comment gating recipe and the
four-stage pipeline were re-read and are unchanged.

## Gap-map rows that moved

| Row | Movement | Remaining gap |
|---|---|---|
| Measuring governance | `claude_code.safety_event` was withdrawn 2026-10-27, six days after it shipped; the docs still describe it; `tool_decision` survives but cannot attribute a refusal to a rule or settings file | No stream now answers "which rule refused this call"; in a `-p` lane only a personal-settings deny is distinguishable, via `source: "user_reject"` |
| Constraint pinning through engine compaction | Idle period published as "about an hour"; surfaces widened to VS Code, the desktop Code tab, Bedrock, Vertex, Foundry and gateways; `DISABLE_COMPACT` is now one-way from a settings file; the re-injection hook is capped at 10,000 characters | No compaction setting of any kind appears in `agentos/`, `tools/`, or `.claude/`, and no lane declares a window or disables compaction |
| Side-channel containment | The sandbox grants a linked worktree writes to the main repository's shared `.git`; before 2.1.314 a `claude -p --resume` worktree had no sandbox protections; two 9.3-critical records show a sandbox trusting an agent-chosen path | No Agent OS tier states a minimum engine version or checks at runtime that the sandbox is on; the local API's authorization path is still unread |
| Sandbox tiers | `excludedCommands` means every command in a call must match; `blockWritesOutsideWorkingDirectories` covers the file tools in every mode (changelog only) | No per-tier answer is recorded, and the file tools are still outside every recorded tier's deny list |
| Agent-written engine memory and skills | The live skills requirements are in `ext-skills` at Beta stage, changeable on maintainer approval; the client matrix shows no Skills support in Claude Code | Agent OS records no approval binding for a skill's bytes, and cannot borrow a host's enforcement because no host it runs on implements the extension |
| Instruction files carry no authority | Hook concurrency, Monitor-tool coverage and PowerShell exit-2 blocking all moved; a settings-source exclusion leaked auto-mode rules | `onFailure` still appears nowhere in the repository, and no Agent OS hook fails closed |
| Forge-native gates | One vendor's reviewer was reviewing the wrong commit until 2026-10-27 and now names the current one | GitHub's approval semantics unread for a fifth week; positioning text still not written |
| Routing and cost | Prices and cache multipliers unchanged; Opus 4.8 fast mode is deprecated with no fallback; effort is now cappable by an admin and settable for subagents; the weekly reset is a fixed per-account time | `agentos/rate_card.json` still stops at the previous generation; the ledger keys outcomes by engine and model, not by effort or cache multiplier |
| Benchmark hygiene | No launch page appeared, so nothing moved; a standards body now requires an executed conformance scenario before a requirement is Final | Agent OS fixtures still report none of the four conditions |

## Proposals that survived the duplicate check

None. Three candidates were considered and each resolved to an evidence
update on an existing brief rather than new work:

- **Engine-version floor and runtime sandbox check for worktree lanes.** The
  worktree `.git` write allowance and the `-p --resume` protection gap are two
  independent primary sources, and they name `agentos/runner/sandbox.py` and
  `agentos/runner/linux_sandbox.py`. But brief 17's side-channel checklist
  already asks each tier to state "how these are handled and how it was
  tested", and "the harness's own git, index, and file-watch commands that run
  outside the sandbox" is already one of its rows. This is a row of that
  checklist with new evidence, not a second brief.
- **Conformance-gated acceptance.** SEP-2484's rule is already the Agent OS
  rule in `agentos/spec_gate.py`. Precedent, not work.
- **A replacement for the withdrawn telemetry.** The substrate is gone; what
  is left belongs in brief 19 as a reduced scope, not a new proposal.

Five briefs carry an `## Evidence update 2026-11-02`: 11, 12, 14, 17 and 19.
Queued Ideas were not checked, for the reason given above, so a proposal
already queued could have survived this check. Nothing here queues work or
changes a production contract.

## No-build calls

The earlier calls stand, with one reversed and two added.

- **Reversed.** Last week's call was "do not build a governance-violation
  measurement inside Agent OS before collecting `claude_code.safety_event`".
  The stream no longer exists. The call is now: do not build a violation
  measurement on engine telemetry at all until a published stream attributes
  a refusal to a rule again. A refusal count with no `rule_source` does not
  answer the Governance Decay question, and a six-day-old event that was
  withdrawn is a warning about building on any unversioned vendor stream.
- Do not treat an extension's MUST as a stable contract. The skills
  requirements sit at Beta, where breaking changes need only maintainer
  approval, and their change vehicle is a decision log rather than a vote.
  Cite them as a design precedent and record the binding in the mission
  record.
- Do not raise a compaction mitigation's budget past 10,000 characters. The
  re-injection channel is capped there with no setting to raise it, and
  overflow becomes a file path Claude is not asked to read. An index that
  fits beats a document that does not.

## Watch list

Carried forward, still unreachable: SWE-Bench Pro Verified replication,
Terminal-Bench 4 third-party tables, Cursor and OpenAI release notes and
pricing, the 2026-09-01 GitHub Copilot approval semantics and the later
Copilot review entries, and EvilGenie (arXiv:2511.21654), still the first
arXiv item to read when the host is reachable.

New:

- Whether `claude_code.safety_event` returns, is removed from the monitoring
  page, or is replaced by attribution on `tool_decision`.
- Whether `permissions.blockWritesOutsideWorkingDirectories` reaches the
  settings reference, and whether its scope allows a managed deny.
- Whether idle compaction reaches headless and SDK runs, and whether the
  settings page drops the feature-flag condition the changelog already has.
- Whether the Skills extension leaves Beta, and whether any host in the client
  matrix that Agent OS runs on implements it.
- Whether SEP-3398 reaches Final, fixing the next spec revision at late March
  2027.
- Whether the pricing page records the Opus 4.8 fast-mode removal by
  2026-11-30.

## Leads from search, not evidence

Recorded so next week does not re-find them. None is verified. Secondary
write-ups place two GitHub Copilot code-review changes in the unread window, a
Balanced default effort on 2026-09-28 and API support with a per-request
effort level on 2026-10-02, and say Copilot code review consumes Actions
minutes; the same sources say the coding agent now reviews its own changes
before opening a pull request. Search surfaced two routing benchmarks absent
from this corpus, TwinRouterBench (arXiv:2605.18859, May 2026, a step-level
router benchmark with a static and a live track) and CodeRouterBench from the
Agent-as-a-Router paper already cited; both are arXiv and unreadable here. A
secondary account dates Cursor 3.1 to April 2026 and reports releases up to
3.11 in July 2026, which does not match this corpus's assumption that Cursor
ships weekly, and no Codex release surfaced at all.

## Refresh

Written by the weekly routine in
`.claude/skills/agentos-research-refresh/SKILL.md`. Three notes for the next
run. The Claude Code docs serve a plain-Markdown copy of every page at
`https://code.claude.com/docs/en/<slug>.md`, and `llms.txt` at
`https://code.claude.com/docs/llms.txt` lists every slug; read those instead
of scraping the HTML bundle. `raw.githubusercontent.com` reaches any public
repository, which is how the engine changelog, the MCP specification, the
`ext-skills` specification and the CVE records were verified without
`github.com`. And the fetch tool shares the container's network policy, so a
host the proxy denies is denied there too — `arxiv.org` included.
