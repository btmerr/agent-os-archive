---
title: Agent OS improvement landscape — 2026-10-19 delta
source: Claude Code changelog and docs, Claude Platform pricing, Anthropic news, Claude help centre, MCP specification repository, GitHub advisory database; read 2026-10-19
fetched: 2026-10-19
reverify: 60
topics: verification, review, hooks, compaction, governance, sandboxes, containment, routing, quotas, MCP, CVE
kind: research
corpus_status: current
applies: planning, execution, verification, review
paths: agentos/oracle/transport.py, agentos/policy.py, agentos/routing.py, agentos/rate_card.json, agentos/spec_gate.py, agentos/overseer.py, docs/SECURITY_THREAT_MODEL.md, docs/OPERATIONS.md
---

# Agent OS improvement landscape — 2026-10-19 delta

> Carried over on 2026-11-05 from closed PR #1259 (branch
> `research/refresh-2026-10-19` at `f5a5f97c`), as the 2026-10-27 owner audit
> asked. That PR's edits to `corpus/harness/` were not merged; the 2026-10-26
> and 2026-11-02 notes carry the harness state forward from 2026-10-12. Read
> this note for the findings those notes do not repeat, such as the argv
> identifier finding, the `claude plugin eval` refusals, and the agent-team
> token multiple.

Delta against [the 2026-10-12 note](2026-10-12-agentos-improvement-landscape-delta.md).
That note is not edited.

## Decision summary

Guard every identifier the control plane puts in a child process's argument
list: a critical advisory this week turned an unvalidated `resume` value into
`--mcp-config` and arbitrary execution, and four Agent OS oracle transports
pass an engine-reported `thread_id` straight into argv with no leading-dash
refusal. Stop treating a hook as the boundary, because the vendor's own page
now says to use the permission system instead, and `onFailure: "block"` has no
effect at all on the completion events a delivery gate would use. And treat
elapsed time as a compaction trigger: idle compaction summarizes a 200K-token
conversation after about 54 idle minutes, with no turn and no command.

## Coverage, and what this refresh could not do

Reachable and read today: the Claude Code changelog and the docs on
`code.claude.com`, the Claude Platform pricing page, `anthropic.com` news, the
Claude help centre, the MCP specification repository, and — new this week —
the GitHub advisory database.

Two changes to the method made the last two gaps smaller. First,
`raw.githubusercontent.com` and `git clone` through the proxy both work, so a
public repository can be read as a repository: version-to-date mapping for the
changelog now comes from the commit that added each entry, not from inference.
Second, the same route reaches `github/advisory-database`, so CVE records were
read from their primary JSON this week after three weeks of none.

Still denied by the container's network policy, by direct check (the proxy
answers 403 to CONNECT): `arxiv.org`, `github.blog`, `faros.ai`, `linearb.io`,
`cursor.com`, `openai.com`, `nvd.nist.gov`, `cve.org`, `docs.github.com`,
`modelcontextprotocol.io`, and `alphaxiv.org`. So no arXiv entry has been
re-read for four weeks, and the review-load telemetry rows are unverified for a
fourth week. `api.github.com` still answers only for repositories attached to
the session.

One tooling correction to the last two notes. The container's default `python3`
is 3.11.17, below this repository's `requires-python >= 3.12`; that is why the
repository's tools appeared broken in earlier weeks. `python3.12` and
`python3.13` are both installed, and `python3.13 -P tools/corpus.py` runs
cleanly. The Agent API is still not reachable: `tools/mcpcall.py` needs
`httpx`, which pip installs here, but then the request path needs a working
`cryptography` build the container's Debian package cannot provide. Queued
Ideas were therefore not checked again, and the duplicate check below runs
against the future-ideas shelf and the 2026-09-11, 2026-09-28 and 2026-10-12
notes.

`python3.13 -P tools/corpus.py doctor` reports eight stale sources on this
branch and reported the same eight on `main` before these edits: the seven
vendored CLI digests under `corpus/clis/` (44 days against a 14-day
`reverify`, up from 37 last week) and the 2026-09-30 product-experience audit
note under `corpus/research/` at 19 days. All eight are outside this refresh's
writable paths, and the CLI digests are verbatim `--help` output from the
owner's machine that cannot be regenerated here.

## Verified findings

Every item below was read on 2026-10-19 from the page, repository, or advisory
record cited. Claude Code versions carry the date of the commit that published
the entry: 2.1.299 and 2.1.300 on 2026-10-14, 2.1.301 on 2026-10-15, 2.1.302
on 2026-10-16, 2.1.303 on 2026-10-18. There is no 2.1.297 or 2.1.298.

### The week's shape: a second path around the gate

Four advisory records and seven engine fixes in this window are the same
pattern. The control exists and is enforced on one surface; another surface
reaches the same state without it.

- **CVE-2026-96620** (GHSA-h4mw-j7qp-8mwm, 2026-10-16, CRITICAL). The Python
  `claude-agent-sdk` passed `resume` to the Claude CLI unvalidated, so a value
  beginning with `-` was read as a flag. An injected `--mcp-config` defining a
  stdio MCP server produced "arbitrary command execution at CLI startup that
  bypassed the SDK's permission controls". Fixed in 0.2.121; every earlier
  version is affected. The permission layer was not defeated, it was never
  consulted, because the tool surface was redefined before it loaded.
- **CVE-2026-104850** (MCP TypeScript SDK, 2026-10-06, HIGH). The SDK's OAuth
  client "let the MCP server decide which authorization server received the
  client's OAuth credentials", which could hand a malicious server a stored
  `refresh_token` and `client_secret` with no user interaction.
- **CVE-2026-84360** (Nginx UI, 2026-10-15, HIGH). Configuration-mutation
  routes sit behind `RequireSecureSession()`; `/mcp` and `/mcp_message` carry
  only `AuthRequired()` and expose `nginx_config_add` and
  `nginx_config_modify`. The record's own words: "a security-control bypass
  rather than a missing feature".
- **CVE-2026-105697 and CVE-2026-105699** (Langflow, 2026-10-07, CRITICAL and
  HIGH): command injection through an MCP stdio server configuration, and
  cross-project file disclosure through unscoped MCP resource handlers.
- On the engine side, a sandboxed shell command could write into a
  `--plugin-dir` folder "whose code Claude Code reloads and runs outside the
  sandbox" (2.1.299). Six more sandbox fixes in the same two releases are the
  same handoff shape and are recorded in the routing and sandboxes file.

**The Agent OS exposure, checked in the repository on 2026-10-19.** Four
oracle transports put an identifier into an argument position:
`agentos/oracle/transport.py` extends argv with `["--resume", thread_id]` at
lines 609 and 693, `["--session", thread_id]` at 868 and `["-S", thread_id]` at
933, and the Codex path builds `["exec", "resume", thread_id]` at line 476.
`thread_id` is taken from engine output — `event["thread_id"]` at line 547 —
and no leading-dash or NUL refusal appears in the file. The repository already
knows this guard: `agentos/library_materials.py:61` refuses a ref that
`startswith('-')`. No exploit path was demonstrated here, and no fix was made:
this is research, and the correction is a small bounded change for a mission
(one deliverable, one file, no authorization or production change), not
something to land from a research refresh.

### The hook is not the gate, and the vendor now says so

The hooks page, read today, adds two facts to last week's `onFailure` finding.

`onFailure` has no effect on `Stop`, `SubagentStop`, `TaskCompleted` and
`TeammateIdle`, because exit code 2 on those events sends Claude back to work
rather than blocking, nor on background (`async`, `asyncRewake`) command hooks.
A completion-time or delivery-time check cannot be made to fail closed at all.
And the page states the general rule plainly: "Because the `if` filter is
best-effort, use the permission system rather than a hook to enforce a hard
allow or deny." Failure, for the events where `onFailure` does apply, covers a
hook that cannot start, a non-zero and non-2 exit even when its JSON allowed
the action, a non-2xx HTTP status, a timeout, and output that fails schema
validation.

The engine moved the other defaults toward fail-closed in the same window
without being asked to. Actions a plugin hook can block are now "refused, not
let through, when the hook cannot be handed them or cannot hand back its
answer; a tool that already ran has its result withheld" (2.1.299). A Windows
`PreToolUse` or `PermissionRequest` hook that failed for want of Git for
Windows now blocks the call (2.1.299). An agent hook naming an unavailable
model falls back to the caller's model instead of allowing the action, and
`updatedInput` from `PreToolUse` and `PermissionRequest` hooks is now validated
like Claude's own input (2.1.300).

At the same time a hook's approval stopped outranking the session's own
boundaries: plan mode no longer performs a write that a `PreToolUse` or
`tool.check` hook allowed (2.1.299), and in Cowork cloud sessions a
`PermissionRequest` hook can no longer approve shell commands or subagents,
with a `setMode` in its allow ignored (2.1.299, 2.1.300).

Reading: last week's call stands but narrows. Set `onFailure: "block"` on every
hook that enforces anything, and do not express a delivery or completion gate
as a hook at all, because on those four events no setting makes it refuse.

### Compaction now happens because time passed

Idle compaction, added in 2.1.299, compacts a conversation of 200K tokens or
more left idle for about 54 minutes in a terminal session, so the next message
does not reprocess it after the one-hour prompt cache expires. The threshold is
`CLAUDE_CODE_IDLE_COMPACT_MIN_TOKENS`, `"idleCompaction": false` turns it off
and needs 2.1.290 or later, and 2.1.302 added an `Idle compaction` row to
`/config`.

Every compaction hazard in the corpus assumed a trigger the run could see:
context pressure, or a command. This one fires while a run waits — on a gate,
on a long job, on a person. The prompt-caching page also confirms the
re-injection mechanism from the billing side: compaction "reloads project
context from disk", which cache-hits only if `CLAUDE.md` and memory are
unchanged since the session started.

Resume can also restore the wrong history, not only lose it. Two fixes in
2.1.300 cover a resumed headless or Agent SDK session losing the recent
messages a compaction had kept, and losing its summary or "bringing back
pre-compaction history". A constraint can reappear as easily as it can vanish.

### Skills become a protocol-level instruction channel

SEP-2640, the Skills Extension (`io.modelcontextprotocol/skills`), is Final in
the MCP specification repository, added in the 2026-10-06 merge and edited
2026-10-18. It serves a skill's files as MCP resources under `skill://`, and
its stated motivation is that server `instructions` "are practically bounded in
size". That is a documented route around a descriptor budget: the engine caps
descriptions and server instructions at 4,096 characters, or 16,384 through
tool search, while skill text arrives as resource content.

Its security section is the most specific descriptor-trust text the protocol
has published. Hosts MUST treat skill content as untrusted model input; origin
MUST be visible to the model and MUST NOT be indistinguishable from a local
skill; an MCP-served skill is "a higher-risk surface than remote tool
invocation" because it can place server-authored bytes on the host and direct
the model to run them; no host-side execution without per-skill approval; a
resource read driven by skill content MUST be bound to the skill's origin;
hosts MUST namespace skills by "a host-assigned label, not the server's
self-reported `serverInfo.name`"; `allowed-tools` MUST be ignored for
MCP-origin skills; and a persisted approval MUST be bound to every `uri` and
`digest` observed at approval time and treated as revoked when that set
changes. It also states the limit: "Digests are not a security boundary",
being unsigned and served by the party they are meant to constrain.

Two things follow for Agent OS. The content-bound approval rule is the
descriptor pin brief 17 proposes, written by the protocol for one extension,
and it answers last week's open question about which source a pin names: the
pin is keyed to a host-assigned identity, not to anything the server says
about itself. And the protocol will not supply the other half: the Progressive
Disclosure Working Group charter, merged 2026-10-13, takes on context overload
and token cost across grouping, tool-search and code-mode strategies, declines
to pick one pattern, and puts "Organization for security — organizing and
disclosing primitives to clients based on their privilege level" out of its
mandate. Privilege-scoped tool surfaces stay the control plane's job.

Elsewhere in the same release the descriptor budget stopped being uniform by
origin: from 2.1.299, descriptions and instructions from Anthropic's
first-party MCP servers at `api.anthropic.com` "reach Claude in full instead of
being cut at 4,096 characters". And redirects stopped being a source swap in
one client: requests to claude.ai's connector proxy, to Anthropic-hosted MCP
servers, and from the session's MCP proxy no longer follow HTTP redirects. The
specification version is unchanged at 2026-07-28.

### Independent review gets a published standard, with an asymmetry

Anthropic's evaluator update (2026-10-15) names what an evaluator needs:
expertise including "understanding the way evaluations can go wrong, such as
alignment faking"; independence, meaning no equity and no financial or
operational dependence; enough access, including into how the system was built
and how its safeguards work; and freedom to publish. Six METR employees now
hold "employee-like access" with company hardware and internal tools, and METR
publishes its own assessments.

The asymmetry is on the page: Anthropic cannot veto publication but can require
redaction in predefined categories and "ultimately decides what information
does and does not fall into these categories", while METR "reserves the right
to make certain statements about the level of access and information it
received".

Reading: these four properties are the test to hold an Agent OS binding review
to, and two of them — access to the exact commit and a recorded verdict — Agent
OS has by construction. The redaction clause is the caution for the product
story: when the reviewed party controls what the reviewer may say, the
dependable signal is the reviewer's statement about its own access, which is
exactly what a recorded, exact-commit review provides.

### A green harness run can be an unrun harness

Two defects in this window produced success without work. `claude plugin eval`
passed runs the API had refused; a run that ends on an API error now scores 0
without grading and makes the suite exit 1 (2.1.299). And workflow agents
sometimes skipped their step while the run still reported success, after
reading a harness note that their task text carries no user authority (fixed
2.1.301).

This is the Agent OS rule about exit status rather than displayed output,
observed from the outside. A fixture that reads a summary line cannot tell a
pass from a refused or skipped run.

### Routing: the rungs have different switching costs

Prices re-verified on the pricing page and unchanged: Opus 5.5 $4/$20 per MTok
($8/$40 fast mode, cache read $0.20), Sonnet 5.5 $2/$10 with $0.10 cache reads,
Haiku 5.5 $0.10/$0.50 up to 100,000 prompt tokens and $0.50/$2.50 over. Two
rows the Agent OS rate card cannot express at all are now published: Fable 5.1
at $10/$50 and Mythos 5.1 at $10/$50 under "Additional models". Last week's
finding that `agentos/rate_card.json` stops at Sonnet 5 and Opus 5 therefore
widens rather than ages.

Three mechanisms, all from the prompt-caching page, change what an escalation
ladder costs.

- A model switch always recomputes the entire request, and so does a skill or
  command whose frontmatter names another model. Changing effort mid-session
  keeps the cache on Opus 5.5, Sonnet 5.5, Haiku 5.5 and Fable 5.1 with an API
  key or a subscription — but not on Bedrock, Google Cloud's Agent Platform, a
  Claude apps gateway, or with `CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS`. An
  effort rung is nearly free to climb where a model rung is not, and only on
  some providers.
- Automatic model fallback is a routing event the ledger cannot see: when a
  safety classifier flags a request in a category that has a fallback model,
  the request re-runs there and "the session continues there". The model that
  ran is then not the model that was chosen.
- The cache is scoped to one machine and directory, and sequential sessions
  share a prefix only when the startup git snapshot matches. A worktree per
  mission pays its own cold prefix. That is a price of the isolation the
  execution contract requires, not a defect to fix.

Two vendor telemetry figures from the costs page, both the vendor's claim:
about $13 per developer per active day and $150-250 per month across enterprise
deployments, with 90% of users under $30 per active day; and agent teams using
"approximately 7x more tokens than standard sessions when teammates run in plan
mode".

Spend ceilings leaked in the same window. A mod that submitted a prompt every
turn kept a headless run going past `--max-turns`, `--max-budget-usd`, an
interrupt, or the end of the host's conversation (fixed 2.1.299). A Claude apps
gateway served models a policy's `deniedModels` blocked (2.1.299). And
switching to a model with a smaller context window could spend usage credits on
a summary by the previous model without asking (fixed 2.1.301), so a routing
decision can itself trigger a billed compaction.

The help centre was re-read and is unchanged: a five-hour session limit, a
weekly limit, a separate weekly Fable limit on Max, and no numeric weekly
figure anywhere.

### The forge reviewer is metered and pausable

Three fixes on 2026-10-14 name states the vendor's PR reviewer can be in. Code
Review has a monthly spend limit, with its spend-limit comment and check-run
card now linking the Usage page. A repository can be "paused for this
repository". And `@claude review` comments from write-access users whose GitHub
organization membership is private were ignored, and now start a review.

So an operator gate built on an external reviewer's findings inherits a meter
and an off switch. Any such lane has to treat "no verdict" as different from
"no findings" and say which one blocks. GitHub's own approval semantics remain
unread for a fourth week.

### Authority still fails at the spelling, now with over-reach

The releases add a shape the earlier windows did not have: an allow rule that
reached further than it named. `mcp__a` allowed a server named `a__b` or `a_`
until 2.1.299 limited MCP allow rules and agent `tools:` lists to the named
server. In the same release, deny and ask rules for `mcp__<server>` did not
apply when the normalized name contains a double underscore; servers named
`constructor` or `prototype` were never connected while tools of one named
`constructor` or `toString` asked for permission even in auto and bypass modes;
`__proto__` keys silently removed from values handed to mods' hooks could skip
another mod's `tool.check` guard; a settings file was ignored outright when
`enabledMcpjsonServers` held a plain string; and skill or command names
carrying hidden, direction-changing or blank-like characters are no longer
offered until renamed.

Credentials moved on the same spelling. Managed-settings, feature-flag,
startup, fast-mode, profile and feedback requests to Anthropic carried the API
key configured for a third-party `ANTHROPIC_BASE_URL` gateway until 2.1.299.
And the resume line printed at exit now names the session by ID "so that
nothing in a session name can run when the line is pasted".

## Gap-map rows that moved

| Row | Movement | Remaining gap |
|---|---|---|
| Instruction files carry no authority | Vendor page now says to use the permission system, not a hook, for a hard allow or deny; `onFailure` proven inert on `Stop`, `SubagentStop`, `TaskCompleted`, `TeammateIdle` and background hooks; plugin-hook transport failures now refuse the action | `onFailure` still appears nowhere in the repository, and no Agent OS completion gate can be expressed as a hook that fails closed |
| Constraint pinning through engine compaction | Idle compaction makes elapsed time a trigger; resume can restore pre-compaction history as well as drop it | No compaction or idle-compaction setting appears in `agentos/`, `tools/` or `.claude/`, so a waiting mission inherits the host default |
| Tool-descriptor pinning | SEP-2640 specifies content-bound approval keyed to every `uri` and `digest`, a host-assigned label rather than `serverInfo.name`, and states digests are not a security boundary | Agent OS pins nothing; the protocol excludes privilege-scoped disclosure, so the tool-surface decision stays local |
| Side-channel containment | Seven sandbox fixes in two releases, all trust handoffs, including a sandboxed write into a folder whose code runs unsandboxed; four primary CVE records read | No per-tier answer recorded; the handoff checklist is written but untested against any Agent OS tier |
| Argument-surface integrity (new) | A critical CVE turned an unvalidated resume value into `--mcp-config` and arbitrary execution | Four Agent OS transports pass an engine-reported `thread_id` into argv with no leading-dash refusal |
| Routing and cost | Effort rungs keep the prompt cache on current models while model rungs never do; model fallback changes which model ran; cache is per directory | `agentos/rate_card.json` still stops at Sonnet 5 and Opus 5, now missing Haiku 5.5, Fable 5.1 and Mythos 5.1; the ledger keys outcomes by engine and model, not by effort, provider or prompt-length band |
| Forge-native gates | The vendor reviewer is documented as metered and pausable per repository | GitHub approval semantics unread for a fourth week; positioning text still unwritten |
| Benchmark hygiene | An eval harness scored API-refused runs as passes until 2.1.299; a workflow agent reported success while skipping its step | Agent OS fixtures still record none of the four conditions, and no lane asserts the child's exit status is the verdict |

## Proposals that survived the duplicate check

None. No new brief this week.

Seven candidates were weighed against the shelf and the last three notes.
Argument-surface validation is the one new item, and it fails the brief test by
being too small rather than too weak: one deliverable in one file, no
authorization or production-infrastructure change, which CLAUDE.md routes
through a mission. Idle compaction and the resume-history return are brief 11.
Effort-versus-model switching cost, the fallback model and the cache scope are
brief 12. The agent-team token multiple is brief 10. The evaluator independence
properties are brief 14. The eval-harness false green is briefs 15 and 18.
SEP-2640's content-bound approval and the progressive-disclosure exclusion are
brief 17. Evidence updates were appended to briefs 10, 11, 12, 14, 15, 17 and
18.

Queued Ideas were not checked, for the reason given above, so a proposal that
is already queued could have survived this check. Nothing here queues work,
changes a production contract, or adds a brief.

## No-build calls

The 2026-09-11, 2026-09-28 and 2026-10-12 calls stand. Four to add:

- Do not express a delivery, completion, or subagent-stop gate as an engine
  hook. On those events no `onFailure` value refuses the action, and the
  vendor's page directs hard allow and deny to the permission system.
- Do not build a compaction-survival mitigation before setting the window or
  turning compaction off for the lane. Idle compaction means a run that waits
  can be compacted without doing anything, and the setting is free.
- Do not build a descriptor-pinning mechanism that trusts a digest as proof of
  trustworthy content. SEP-2640 says it plainly: the digest and the content
  come from the same party, so a pin detects change and nothing more.
- Do not add an argv-validation framework. The correction is a refusal of
  values that could be read as options at the four transport call sites, which
  is a mission, not a lab.

## Watch list

Carried forward, still unreachable from this container: SWE-Bench Pro Verified
replication, Terminal-Bench 4 third-party tables, the Faros and LinearB
telemetry rows, the 2026-09-01 GitHub Copilot approval semantics and the
2026-09-18, 2026-09-23 and 2026-10-02 Copilot review entries, Cursor and Codex
releases, and Spec Kit `--require-spec`.

New:

- Whether `onFailure` ever reaches `Stop`, `SubagentStop`, `TaskCompleted` or
  `TeammateIdle`, and whether managed settings gain a way to require it.
- Whether idle compaction's 200K threshold or its surfaces change, and whether
  cloud and headless sessions adopt it.
- Whether any client implements SEP-2640's content-bound approval, and whether
  the Progressive Disclosure Working Group's exclusion of privilege-scoped
  disclosure is revisited by another group.
- Whether a further `claude-agent-sdk` or MCP SDK advisory lands in the same
  class as CVE-2026-96620 and CVE-2026-104850, which is now checkable here
  weekly from the advisory database.
- Whether the sandbox runtime leaves beta research preview, and whether the
  protected-path groups extend to repositories created during a session.

## Leads from search, not evidence

Recorded so next week does not re-find them. None is verified and none
supports anything above.

- EvilGenie (arXiv:2511.21654) is older than last week's note implied: v1 was
  submitted in November 2025 with a revision in May 2026, so it is not a new
  item. Two independent secondary summaries agree on its headline — an LLM
  judge detects unambiguous reward hacking well, held-out tests add little, and
  explicit reward hacking was observed in two production coding agents — but
  the page is still unread and the holdout-split figures differ between
  summaries.
- Sandbox-escape research from July 2026, surfaced by search this week and
  hosted where this container cannot reach: Pillar Security's seven findings
  against Cursor, Codex CLI, Gemini CLI and Antigravity, reported as exploiting
  "a gap between what the sandbox restricts and what a trusted component
  outside the sandbox later reads, runs, or scans", with CVE-2026-48124 fixed
  in Cursor 3.0.0 and a Codex CLI allowlist bypass fixed in 0.95.0; and Cato
  Networks' CVE-2026-50548 and CVE-2026-50549. The class matches this week's
  primary engine fixes exactly, which is why it is worth verifying when a host
  is reachable.
- GitSpawn and CVE-2026-82533, carried from earlier notes, still unverified.
  The advisory database does not carry CVE-2026-82533, nor the Cursor
  identifiers CVE-2026-48124, CVE-2026-50548 or CVE-2026-50549, checked by
  content search on 2026-10-19. That database indexes advisories against
  package ecosystems, so an application or IDE CVE can be absent from it
  legitimately; these four need a national-database source, which stays
  denied here.
- Secondary reports still place a Balanced default for Copilot review on
  2026-09-28 and REST and GraphQL review requests with per-request effort on
  2026-10-02.

## Refresh

Written by the weekly routine in
`.claude/skills/agentos-research-refresh/SKILL.md`. Two method notes for next
week: run the repository's tools with `python3.13 -P`, and read public
repositories by cloning them through the proxy, which is how the changelog
dates and the CVE records in this note were obtained.
