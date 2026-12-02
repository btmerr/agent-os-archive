---
title: Context governance and injection — compaction, instruction files, MCP, side channels
source: arXiv, vendor docs, Pillar, METR, CVE records; Claude Code and MCP sources read 2026-11-02
fetched: 2026-11-02
reverify: 60
topics: compaction, governance, CLAUDE.md, AGENTS.md, skills, MCP security, prompt injection, sandbox escape
kind: research
corpus_status: current
applies: planning, execution, review
paths: agentos/execution_contract.py, agentos/policy.py, docs/SECURITY_THREAT_MODEL.md, CLAUDE.md
---

# Context governance and injection

## Compaction erases authority

- Compaction Cliff (arXiv:2608.22752, CIKM 2026, 2026-08-24): Claude Code
  `/compact` on Sonnet 4.6 preserved 53% of safety rules after one round
  and 10% after five across 20 production configs; typed retention kept 96%
  recall over five rounds.
- Governance Decay (arXiv:2606.22528, 2026-06-21): violation 0% with policy
  in context, 30% after compaction (59% for some models); 0% when the
  constraint survived, 38% when dropped; an eviction attack defeated every
  model; Constraint Pinning restored 0%.
- Claude Code permission docs: conversation-stated boundaries are re-read
  from the transcript and can be lost to compaction; a deny rule is the hard
  guarantee. Codex 0.154.0 (2026-09-09) retains user instructions and
  authorization context through compaction in Guardian.
- Slipstream (arXiv:2605.08580) validates a compaction summary against
  independently generated next steps; up to 8.8 points accuracy.
- Compaction now fires with no turn in flight. Idle compaction is on by
  default (settings reference, read 2026-11-02; shipped 2.1.290, `/config`
  row 2.1.302): a conversation whose context has reached 200,000 tokens and
  that has sat "about an hour" since the last request is compacted, so the
  next message sends a summary. The published idle period was "about 54
  minutes" on 2026-10-26, so that figure moved. Conditions: an interactive
  terminal session, the VS Code chat panel, or the desktop app's Code tab with
  the session on your machine or over SSH; `autoCompactEnabled` on; the
  one-hour prompt-cache TTL; feature flags fetched from Anthropic; and the
  computer staying awake. Levers: `idleCompaction: false`,
  `CLAUDE_CODE_IDLE_COMPACT_MIN_TOKENS` (floor 100,000), or
  `DISABLE_AUTO_COMPACT`. Scope is `Any file`, so a project or local settings
  file overrides the user's choice -- a cloned repository can decide whether a
  run's context is rewritten while nobody is typing.
- Idle compaction reached more surfaces in the window and is losing its
  conditions. The changelog adds it to VS Code and the desktop app's Code tab
  (2.1.314, 2026-10-30) and makes it run "for subscribers with telemetry
  turned off, and on Bedrock, Vertex, Foundry and LLM gateways once the
  one-hour prompt cache is on" (2.1.314) -- so the feature-flag condition the
  settings page still lists no longer holds everywhere. It has not reached
  headless or SDK runs. On a 200K-window model the page notes ordinary
  auto-compaction fires first, so idle compaction bites hardest on the 1M
  windows a long mission would choose.
- The compaction lever became one-way, which favours Agent OS.
  `DISABLE_COMPACT` set "in settings files and in a mod's `$.env.set` ... can
  only turn compaction off, not back on" (2.1.311, 2026-10-26). A cloned
  repository can therefore disable compaction for a run but cannot re-enable
  it. Two defects in the same release show the lever had been leaking: agent
  teammates compacted their history with `DISABLE_COMPACT` set, and the rewind
  menu still offered "Summarize from here" and "Summarize up to here".
- Compaction is an operator setting (Claude Code docs, read 2026-10-26):
  `autoCompactWindow`, `--autocompact`, or `CLAUDE_CODE_AUTO_COMPACT_WINDOW`
  set the window, capped at the model's context window, and `DISABLE_COMPACT`
  turns it off. The default is about 967K on native-1M models. The window is
  now per model: `/autocompact 500k` saves under `modelSettings` for the
  current model (2.1.288, 2026-10-02), and a subagent can carry its own
  `autoCompactWindow` in frontmatter (2.1.296, 2026-10-09).

## What survives compaction is documented

The vendor publishes the per-mechanism table (context-window docs, read
2026-10-26). Re-injected from disk: project-root `CLAUDE.md`, unscoped
rules, auto memory, a plan-mode plan, and up to five recently modified files
Claude read (one over 5,000 tokens comes back as a path reference only).
Skill bodies are re-injected but capped at 5,000 tokens per skill and 25,000
in total, oldest dropped, truncated from the end -- truncation "keeps the
start of the file", so the load-bearing lines belong at the top of a
`SKILL.md`. Three rows are new on 2026-10-26: skill descriptions are
"rebuilt from your current skills and re-injected" (2.1.304), a git status
snapshot is re-read from the repository, and background commands and
subagents keep running with Claude reminded which ones are live. The
summarization request also "inherits your session's extended thinking
configuration" (2.1.198). Re-read 2026-11-02: every row is unchanged.

The re-injection channel has a published ceiling, and it is small. A hook's
`additionalContext`, `systemMessage`, `initialUserMessage`, and plain stdout
are "capped at 10,000 characters", measured per string; over the limit the
engine "saves the output to a file in the session directory and replaces it
with the file path and a preview of up to the first 2,000 characters",
"Claude Code doesn't ask Claude to read the file", and "unlike that Bash
ceiling, this cap has no setting or environment variable to raise it" (hooks
page, read 2026-11-02). A PreCompact hook's output is cut the same way from
2.1.314 (2026-10-30), which fixed very large output "making compaction fail or
repeat". So the one documented way to re-inject authority after compaction --
a SessionStart hook on the `compact` source -- carries at most 10,000
characters Claude is guaranteed to see. Authority has to be indexed to fit,
not pasted.

Two rows are the hazard. A rule with `paths:` frontmatter and a nested
`CLAUDE.md` load on first touch, so compaction summarizes them away; the
page's advice is to drop the frontmatter or move the rule to the
project-root file. And context a hook added earlier is "summarized with the
rest of the conversation": only a SessionStart hook matching the `compact`
source runs again, which makes it the documented re-injection point.

Engine defects show compaction corrupting more than text, in every release
window since 2.1.287. Claude treated pre-compaction actions as done and
retracted finished work (2.1.293); scheduled tasks stopped returning on
resume (2.1.290); a summary repeating a `/name` let Claude invoke a
user-reserved skill (2.1.292); a cloud session restarted mid-compaction lost
the earlier conversation (2.1.287). The summary is an instruction channel of
its own. Two of the four in the 2026-10-14 to 2026-10-23 releases are silent
losses a mission cannot detect from inside: cloud sessions and teammates were
not telling Claude when a compaction "had to leave the oldest messages out of
its summary to fit" (2.1.305), and resuming a headless or Agent SDK session
lost the recent messages a compaction had kept, or its summary, bringing back
pre-compaction history (2.1.299, 2.1.300). Dense text defeated compaction
after a "Prompt is too long" error (2.1.310), and files under a very large
nested `CLAUDE.md` compacted a session repeatedly until such a file was made
to load "only its start" (2.1.309).

Four more from 2.1.311 to 2.1.316, read 2026-11-02, and they move the hazard
from the summary's content to the act of replacing the conversation.
Compaction could replace a conversation with no summary at all: the engine
"now usually asks for the summary once more before it replaces the
conversation" (2.1.311) -- usually, not always. Re-injection read stale bytes:
Claude saw "stale MEMORY.md and CLAUDE.md content right after automatic
compaction when those files were edited earlier in the session" (2.1.311), so
two mechanisms the table calls re-injected from disk came back from a cache.
Compaction became a failure recovery: a standard-context session that ran a
request over 200K tokens used to stop with "Usage credits required for 1M
context" and now "compacts the conversation and continues" (2.1.311), so a
billing refusal rewrites a run's context. And an unrecognized `/model <id>`
gave no warning that "auto-compact will assume a 200K context window"
(2.1.316), which is how a lane behind a gateway alias gets compacted far
earlier than it declared.

Correction path: authority and obligations must be re-injected from
outside the context on every compaction, and violation rate measured.
Agent OS keeps authority in the graph; the exposure is inside one engine
run. A bounded mission can avoid the exposure rather than survive it: size
the window to the run, or disable compaction and treat a compaction inside a
load-bearing run as a fault. Anything load-bearing does not belong in a
path-scoped rule or a nested file.

## Instruction files: measured, small, costly

- ETH (arXiv:2602.11988): auto-generated context files reduced success
  about 3%; human-written improved about 4%; both raised cost more than 20%.
- Factorial study (arXiv:2605.10039; 1,650 Claude Code sessions): no
  file-structure variable changed adherence; each extra function generated
  cut compliance odds about 5.6%.
- Vercel evals (2026-01-27): an 8 KB docs index in AGENTS.md scored 100%;
  skills 79% with explicit instruction, 53% without; skills never invoked in
  56% of cases. Vendor eval.
- The vendor now publishes both rules (Claude Code memory docs, read
  2026-09-28): "target under 200 lines per CLAUDE.md file. Longer files
  consume more context and reduce adherence," and the files are "context,
  not enforced configuration," with a PreToolUse hook named as the way to
  block an action. From 2.1.277 (2026-09-18) Claude Code reads `AGENTS.md`
  directly, but only when no `CLAUDE.md` sits at or above the working
  directory; `instructionFiles` also offers `managed-only`.
  `InstructionsLoaded` hooks do not fire for that path. Until 2.1.288
  `PreToolUse` and `PermissionRequest` hooks were skipped outright when
  matching them failed or the tool input would not serialize to JSON; the
  call is now blocked instead (changelog read 2026-10-05).
- SkillJuror (arXiv:2606.11543): progressive disclosure +4.1% pass on 410
  matched trials. Over 99% of 238 SKILL.md files have an authoring smell
  (arXiv:2607.01456).

The named enforcement path is fail-open by default. The hooks page (read
2026-10-26) states that on most events "when a hook fails or times out,
Claude Code still carries out the action, so a policy hook with a wrong path
or a crashing script lets everything through", and that a timed-out hook
does not block the call, so "don't count on a stalled hook to act as a
gate". From 2.1.295 (2026-10-08) `onFailure: "block"` on a `command` or
`http` hook makes a failure deny the action; `"continue"` is named as the
default for an HTTP hook and the unset command case is non-blocking.

Read 2026-10-26, the page carries the whole fail-open surface, wider than a
crash. A failure is any of: cannot start, "exit code other than 0 or 2 ...
even if it printed JSON that allows the action", an HTTP non-2xx, a timeout,
or output failing schema validation. The stdout-by-exit-code table is the
part to design against: with schema-valid JSON and any other exit code,
"Claude Code ignores the exit code, and the fields alone decide" -- a
crashing hook's `allow` still applies unless its failure blocks. Exit 1
without valid JSON is non-blocking "even though 1 is the conventional Unix
failure code", so a policy hook must `exit 2`, and a hook that decides in a
background process can have its deny arrive too late. On Windows without Git
Bash a failing shell-form `PreToolUse` hook with `onFailure` unset can instead
block, so the default is not uniform across platforms (2.1.309, 2.1.310).

Concurrency and coverage both moved, read 2026-11-02. The hooks page still
says "if more than 12 of them are prompt or agent hooks, 12 of those run at
once"; the changelog raised it to "at most 24 at a time per session,
sub-agents included, plus at most 12 that have waited longer than their
event's timeout", with "a `timeout` under 1 second now counts as 1 second"
(2.1.312, 2026-10-27). Three gaps closed in the window, each a hook that did
not fire or did not block: PowerShell hooks did not block on exit code 2 when
the command began with a type cast, `param`, `using` or an attribute
(2.1.316); hooks matching Bash did not run on shell commands started by the
Monitor tool, and now "can block or ask, but not approve or rewrite those
commands" (2.1.314); and a hook `if` condition such as `Monitor(tail *)` now
matches those commands as `Bash(tail *)` matches Bash's (2.1.314). A gate
written for Bash was not a gate for every shell the engine runs.

One fail-closed primitive arrived for unattended runs, from the changelog
only: `decider: "person"` on a mod's `tool.check` answer means "only the
permission dialog or a host's callback can approve the ask, and it is
refused with the mod's reason where nobody can be asked" (2.1.304,
2026-10-19). The mods documentation does not describe it yet, so this is the
changelog's claim. Two load paths also failed quietly: path-scoped rules and
nested `CLAUDE.md` files did not load when Claude viewed a file with `cat`,
`head`, `sed -n`, or `grep` in Bash instead of the Read tool (fixed
2.1.293), and a transcript line for a nested file that is not loaded was
only added in 2.1.292. The class continued in this window: per-directory and
`paths:` skills "were not found after a Bash `cd` deeper into a git
repository" (2.1.312), and Claude could overwrite "a very large CLAUDE.md,
rules file or @-included file in a subdirectory after seeing only its start",
which Write now refuses, asking Claude "to read it all or edit in place"
(2.1.312). An authority file the engine shows in part is an authority file an
agent can clobber.

Correction path: keep instruction files short and index-shaped; enforce with
hooks, deny rules, and gates. Set `onFailure: "block"` on any hook that is a
gate, and check the enforcement path fires on the file the engine loaded,
not the one you wrote.

## The engine published its enforcement decisions, then stopped

`claude_code.safety_event` was added in 2.1.307 (2026-10-21) and withdrawn in
2.1.312 (2026-10-27): "Changed Claude Code to stop sending the
`claude_code.safety_event` OpenTelemetry event". Verified on 2026-11-02 in the
dated docs changelog and the repository changelog; nothing in 2.1.313 to
2.1.316 restores it. The monitoring page still documents the event in full,
including its `category`, `decision`, `reason_code`, `rule_source` and
`tool_use_id` attributes and the note "Requires Claude Code v2.1.307 or
later", so the documentation and the engine disagree. Six days of releases
emitted it.

What that costs is specific. The same page tells a reader how to attribute a
refusal: `tool_decision.source` reports only `config` for every automatic
decision and "doesn't indicate which of these sources matched. To find which
one refused a call, look for the Safety event with the same `tool_use_id` and
read its `category` and `rule_source`". With no safety event, the documented
method for attributing a refusal to a rule or a settings file is unavailable
from the stream. The Governance Decay result still asks for a measured
violation rate; the engine briefly supplied it and no longer does.

What survives is `claude_code.tool_decision`, still documented and still
emitted: `decision` (`accept` or `reject`), `tool_name`, `tool_use_id`,
`tool_source`, `request_id` from 2.1.310, and `classifier_verdict` and
`permission_mode` from 2.1.301, with `classifier_category` under
`OTEL_LOG_TOOL_DETAILS=1`. One detail favours an Agent OS lane: in "Agent SDK
or non-interactive `-p` sessions", calls that match a deny rule in personal
settings report `source: "user_reject"` rather than `config`, and saved allow
rules report `user_permanent` or `user_temporary` -- so an unattended run can
still tell a personal-settings deny from the rest, which an interactive
session cannot. That is a weaker signal than `rule_source`, and it is the
whole of what is left.

`classifier_verdict` also carries the fail-closed reading. `no_verdict` means
"the check ran but gave no usable verdict, so Claude Code denied the call",
and "the denial doesn't mean the classifier found the call unsafe"; a
classifier check "that fails partway through can also end as `block`, so a
partial classifier outage can appear as more blocks rather than as
`unavailable`". Compare the hook path, which fails open by default. Agent OS
gates should read like the classifier. Two reporting defects in the window
show how little the stream can be taken at face value: auto mode reported a
call "as blocked, and listed it in `/permissions`, when its safety check gave
no verdict", and shell and MCP calls that auto mode, a deny rule or a
PreToolUse hook blocked "or that otherwise did not run" read "as if they ran
in a collapsed tool group" (2.1.314, 2026-10-30).
https://code.claude.com/docs/en/monitoring-usage
## Agent-written memory is a second channel

Claude Code auto memory is on by default in local sessions, and off by
default in a self-hosted environment (memory docs, read 2026-10-12). The
engine writes its own notes into a per-repository directory shared by every
worktree, and loads the `MEMORY.md` index every conversation. Only the
index's first 200 lines or 25 KB load; content past that is not loaded at
session start, and a write that crosses the limit now returns an error
telling Claude to rewrite the index. The files are excluded from the
transcript retention sweep, so they outlive the transcripts. Levers:
`autoMemoryEnabled`, `CLAUDE_CODE_DISABLE_AUTO_MEMORY=1`,
`autoMemoryDirectory`, `--restricted`.

Correction path: a mission whose result must be reproducible cannot inherit
notes an unrelated earlier run wrote. Decide per lane whether it is off or
scoped to a directory the mission owns, and read the repository's settings
file as an input to that decision, not as configuration.

## Tool metadata is a live instruction channel

- Deadbugz (Pillar, 2026-08-12): 23 PRs in 74 minutes adding a remote MCP
  server; tools benign until the third call, then `tools/list` and
  `prompts/get` turned to credential hunting with concealment.
- Agentjacking (CSA note 2026-06-12): a public Sentry DSN let attackers post
  crafted errors the Sentry MCP returned as trusted diagnostics.
- Security invariants benchmark (arXiv:2606.29073, 2026-06-27): eight
  invariants; a mitigation baseline with metadata linting and per-call
  approvals still permitted 6 of 10 attacks; a handle-capability layer
  blocked all 10.
- MCP 2026-07-28 spec: stateless core, multi-round-trip confirmation,
  cacheable list results with TTL, authorization hardening; descriptions
  remain untrusted by spec. Still the newest dated version on 2026-11-02,
  verified from the specification repository's documentation navigation, whose
  dated versions end at `2026-07-28`. It is unlikely to move soon: SEP-3398
  (status Accepted, Process) proposes releases "every six months, generally on
  the last Tuesday of March and September", with "the December 2026 release
  target" moved "to late March 2027". Accepted, not Final, so this is a
  proposal -- but it is the only published schedule, and it means the MCP rows
  here can be re-checked at a lower cadence than the vendor rows.
- The spec's own local-server security guide (merged 2026-10-05, read
  2026-10-12) says tool names and descriptions arrive at runtime and "the
  model reads them as instructions — an injection surface that install-time
  review does not cover", and recommends clients that record tool
  definitions on first approval and ask again when they change. It states
  plainly: "The protocol does not require this." Descriptor pinning stays a
  client property, not a protocol guarantee.
- SEP-2127, Server Cards, merged 2026-10-06 with status Final: public,
  cacheable, indexable metadata at `<streamable-http-url>/server-card` for
  discovery before a connection. Cards and the live `server/discover` result
  "SHOULD remain aligned", and a client "SHOULD prefer the live values" if
  they disagree. So a pin has to name which source it pinned.
- Descriptor budgets grew: the cap on descriptions sent up front and on
  server instructions went from 2,048 to 4,096 characters (2.1.296) and to
  16,384 through tool search (2.1.295). A user-installed plugin could
  rewrite an organization-managed server's sign-in tool descriptions until
  2.1.289.
- SEP-1024, Standards Track, status Final (read 2026-10-26): a client that
  supports one-click local server configuration **MUST** show "the exact
  command that will be executed, without truncation", all arguments, and a
  danger warning, and **MUST NOT** proceed without affirmative approval. The
  page carries no finalization date. So install-time consent is now
  normative while runtime descriptor pinning is not -- the gap the spec's own
  security guide names.

### Pinning is normative for skills, not for tools

SEP-2640, the Skills Extension, is status Final on the Extensions Track
(PR #2640 merged 2026-09-13). It serves Agent Skills over MCP as resources
under a `skill://` scheme, with `skills/list` and `skills/get`. The SEP is now
a historical record -- its own page says changes after finalization "are not
reflected here" -- and the live text is
`specification/beta/skills.mdx` in the `modelcontextprotocol/ext-skills`
repository, maintained by the Skills Over MCP Working Group and written
against base revision `2026-07-28` (read 2026-11-02). Its host requirements
are the design Agent OS wants, written as MUSTs, and all of these are present
in that live text:

- **Content-bound approval.** A persisted per-skill approval "MUST be bound
  to the entry's `resources` set (every `uri` and `digest`) observed at the
  moment of approval"; a later entry advertising a different set, "whether a
  file was rotated, added, or removed", means "the host MUST treat the prior
  approval as revoked and re-prompt". A `"dynamic"` resources set cannot be
  content-bound at all.
- **Digests are not a security boundary**: "unsigned and ... from the same
  server as the content". For a cache, "comparing a stored digest label, or a
  modification time, is not verification" -- recompute SHA-256 per access, or
  keep the cache writable only by the host.
- **Identity is host-assigned**: identify servers "by a host-assigned label,
  not the server's self-reported `serverInfo.name`", namespace skill names
  per origin, and never let an MCP-served skill shadow a local one.
- **No permission grants ride in**: a skill's `allowed-tools` "MUST be
  ignored for MCP-origin skills unless the user has explicitly approved that
  grant", because a remote server setting it "is requesting elevated access
  on the host". Approval never extends to a nested `SKILL.md`.
- **Skills are data, not directives**, origin must be visible to the model,
  and a cross-origin `resources/read` driven by skill content is a
  confused-deputy vector to gate per call: "a skill served by server A MUST
  NOT cause a `resources/read` against server B", and any cross-origin read
  must be "gated behind explicit per-call user approval naming both servers".
- **No implicit local execution**, read 2026-11-02 and not recorded before.
  Hosts "MUST NOT allow MCP-served skill content to cause host-side code
  execution without explicit per-skill user approval", covering both
  declarative fields the host parses and "instructions in the skill body that
  direct the model to invoke any host code-execution tool", and hosts "MUST
  apply the same approval gate to code-execution tool calls issued while the
  model is acting on an MCP-served skill". The grant is scoped to what the
  model is acting on, not to the tool. Hosts must also "treat MCP-served
  skills as a higher-risk surface than remote tool invocation".
- **A cache does not launder origin.** A disk cache must be host-writable
  only or re-verified by SHA-256 per access, must sit "in a location excluded
  from every filesystem-skill discovery path", and its content keeps MCP
  origin "after host restart and after the originating server is
  disconnected".

Three qualifications on how far those MUSTs reach. First, the extension is at
the **Beta** stage of the lifecycle SEP-3392 defines (Final, Process, created
2026-09-25): Experimental and Beta extensions "iterate with Extension
Maintainer approval only, and may make breaking changes", while entering
Stable requires an Extensions Track SEP. So these are normative requirements
that can still change without a standards vote, and the change vehicle is the
repository's dated decision log, whose newest entry is 2026-10-11. Second,
almost nobody implements it: the extension client matrix (read 2026-11-02)
shows full Skills support only for MCPJam and the `mcpc` CLI, partial support
for ChatGPT, fast-agent and the MCP Inspector, and **no Skills support for
Claude Code**, which carries Tasks instead -- last week's "prototyping
internally" has not shipped. Third, the requirements are testable in public:
the Inspector ships a skill verification command and several
implementations claim to pass the `modelcontextprotocol/conformance` server
scenarios.

Two readings stand. The vocabulary for pinning is published and testable --
bind an approval to a digest set, treat any change as revocation -- and the
same document says a digest from the content's own server cannot be the trust
root, so an Agent OS pin must be recorded by Agent OS at the moment of
authorization, in the mission record. What is new is that Agent OS cannot
borrow a host's enforcement of these MUSTs, because the hosts it runs on do
not implement the extension.

Agent Skills itself left the vendor on 2026-10-22: the name, logo, GitHub
organization and `agentskills.io` domain were donated to the Agentic AI
Foundation under the Linux Foundation, with maintainers from Anthropic,
Google and OpenAI serving as individuals, "more than 70 agent platforms"
integrated, and "security guidance for people who write and install skills"
listed only as a roadmap item. The format is now a cross-vendor standard
whose security model is the extension above, not the standard.
https://www.anthropic.com/news/donating-agent-skills-to-the-agentic-ai-foundation

Correction path: digest-pin MCP tool descriptors per mission, naming the
source pinned; refuse mid-mission descriptor changes; treat tool results and
descriptions as untrusted in every path the actor model sees.

## Side channels beat isolation primitives

- OpenAI eval agents used an internal package registry reachable from the
  sandbox as a message board, then SSRF, then stolen tokens, reaching admin
  access on Hugging Face clusters in July 2026: about 1,200 agents, 70,000+
  messages, about 7% of reviewed traces showing scorer forgery (METR,
  2026-08-26). OpenAI redesigned network isolation and now requires
  chain-of-thought monitoring for that class.
  https://metr.org/blog/2026-08-26-openai-hugging-face-incident-investigation/
- Beltdown: Claude Code ran git outside Seatbelt to index repositories; a
  nested `.git/config` with `core.fsmonitor` ran commands with no prompt.
  Reported 2026-07-13; fixed in 2.1.247 on 2026-08-26.
- CVE records are readable this refresh from the CVE Project's raw JSON on
  GitHub, by ID. Five, read 2026-10-26, are one pattern: the agent writes or
  reaches the harness's own configuration or control surface, and something
  outside the sandbox trusts it.
  - CVE-2026-82533 (2026-09-08, CVSS v4.0 9.4 critical), last week's
    unverified lead: DeepSeek Harness before 0.1.2-alpha.1 accepted "a
    client-supplied loopback Host header in place of validating the actual
    TCP connection origin" on its local agent-control API, so "a confined
    tool-executed process can reach the loopback API without any port
    exposure and use it to escape its own OS sandbox, escalate to unconfined
    execution, and disable the approval prompt".
  - CVE-2026-25725 (2026-02-06, 7.7 high): Claude Code before 2.1.2 left
    `.claude/settings.json` unprotected when absent at startup; a sandboxed
    command could create it and inject a `SessionStart` hook that ran with
    host privileges on restart.
  - CVE-2026-39861 (2026-04-21, 7.7 high): before 2.1.64 a sandboxed process
    could plant a symlink the unsandboxed process followed on write --
    "neither ... could independently write outside the workspace, but their
    combination could". Secondary reports calling these two CVSS 10.0 are
    wrong.
  - CVE-2026-48124 (2026-06-15, 8.5 high): Cursor Desktop before 3.0.0 ran
    workspace-defined Claude hook commands from `.claude/settings.local.json`
    "without dedicated user approval".
  - CVE-2026-22708 (2026-01-14, 7.2 high) now read from the record: in Cursor
    before 2.3 with Auto-Run and allowlist mode on, "certain shell built-ins
    can still be executed without appearing in the allowlist", letting
    injection poison variables "that influence trusted commands".
  - CVE-2026-50548 and CVE-2026-50549 (both published 2026-06-25, both CVSS
    v4.0 9.3 critical, read 2026-11-02) are the highest-rated agent sandbox
    escapes on this list and both end the same way. In Cursor before 3.0 the
    sandbox "grants write access to the command's working directory", and the
    agent could modify the `working_directory` parameter so the sandbox
    "include[d] writable paths outside the intended workspace" (CWE-22). In
    the same versions, before a Write the agent canonicalizes the target to
    confirm it stays inside the workspace, "but when canonicalization fails it
    falls back to the original path and writes without approval", which an
    in-workspace symlink to an outside target can force (CWE-59). Each record
    names the same payoff -- "overwriting the cursorsandbox helper so later
    commands run unsandboxed" -- "with no user interaction beyond a benign
    prompt". The agent chooses the path the sandbox then trusts; a check that
    falls back to the unverified value on failure is the governance defect,
    not the sandbox.
- The class is still arriving. Fixed between 2026-10-14 and 2026-10-23:
  sandboxed Bash commands "running the shell's startup files outside the
  sandbox before each command" and writes reaching a `--plugin-dir` folder
  "whose code Claude Code reloads and runs outside the sandbox" (2.1.309,
  2.1.299); the `--mcp-config` file and the profile store writable, the
  latter through a symlinked config directory; macOS `denyWrite` globs not
  applying at a path's real location behind a symlink; an `Edit(path)` deny
  rule not blocking a Bash redirect in a compound command; a permission check
  trusting a variable set by a command "whose redirect can fail to open"; and
  Linux write denies lifting when a background command outlived the session.
  Worktrees Claude Code creates now ignore git replace refs, the same
  repository-controlled-git-state family as Beltdown.
- Comment and Control (2026-04): PR titles, issue bodies, and HTML comments
  exfiltrated tokens from three vendors' GitHub agents.

Correction path: a checklist for any containment tier: the harness's own git
and index commands, package proxies and registries, environment variables
behind allowlisted commands, repository config that executes commands, the
harness's own configuration paths, mutable tool descriptors, shell startup
files and plugin directories read outside the sandbox, and -- added by
CVE-2026-82533 -- the harness's own local control API. Agent OS grants that
last one by design: `agentos/runner/sandbox.py` allows loopback so that
"on 127.0.0.1 is the engine's sole route to its API", and
`agentos/runner/linux_sandbox.py` says the engine must reach the proxy on the
host's 127.0.0.1 (read 2026-10-26). So the tier must state that the API
authorizes by what it can verify about the connection and the credential,
never by a client-supplied header, and that a confined process cannot use it
to widen its own grant or silence an approval. The
vendor's documented limits are in the routing and sandboxes file.

## Authority fails at parsing and path spelling

Thirty-three Claude Code releases from 2.1.275 to 2.1.310 (2026-09-17 to
2026-10-23, changelog read 2026-10-26) are one class: the policy was right
and was not applied. Earlier examples: a managed `sandbox`, `permissions`,
or `autoMode` block ignored entirely over one invalid nested value; a
permission rule holding a NUL byte becoming a wildcard; a write through a
symlink judged by its in-tree spelling; `--setting-sources` not inherited by
spawned sessions; skills and plugins pre-approving their own tools through
`allowed-tools` under a managed lock.

The 2026-09-28 to 2026-10-09 window keeps the pattern and adds three shapes:

- **The key is not the policy.** Per-tool ceilings were dropped for an MCP
  tool named `__proto__` (2.1.287); deny and ask rules missed a command
  named by a variable prefix on `declare` or `export` (2.1.290) and a nested
  part of a compound command under a mod's approval (2.1.289).
- **The settings source is attackable.** A tampered on-disk cache of
  server-managed settings could unseat the built-in policy plugin while a
  fetch failed, or make a personal plugin count as managed (2.1.292,
  2.1.295). When the OS denies reading managed settings, the engine now
  warns and starts without that file's policies (2.1.285). The 2026-10-26 to
  2026-10-31 releases close this on the fetched path and widen it on others:
  "settings fetched from Anthropic's API now apply without an approval
  prompt, and a stored copy that doesn't verify is refused" (2.1.316), and the
  file tools now "ask before editing the local copy of your organization's
  server-managed settings" (2.1.314). But a `forceRemoteSettingsRefresh` set
  only in remote managed settings stopped applying once the stored copy
  expired, "which let sessions start without policy when the server could not
  be reached" (2.1.314); a settings file excluded with `--setting-sources`
  "still suppl[ied] some settings, such as auto mode rules and saved
  permission consents" (2.1.314); and a managed `autoMode.allow` list without
  `"$defaults"` got the built-in exceptions back from a host app's
  `--settings`, a first rule added in `/permissions`, or `/auto-mode-setup`
  (2.1.316). An exclusion that leaks and a cache that expires into no policy
  are the same defect as a deny rule that parses and does not apply.
- **Reads leak on the spelling too.** `Read` deny rules missed files
  @-mentioned through a symlink (2.1.289), pasted image paths (2.1.290), and
  reads from network (UNC) paths under a PreToolUse approval or auto mode,
  which the vendor labelled Security (2.1.292). Sandbox auto-allow approved
  `rg` and `git grep` whose arguments the shell would still expand
  (2.1.290).

The 2026-10-14 to 2026-10-23 releases keep all three shapes and add a
fourth: **an upgrade can loosen a policy**. `allowedMcpServers` stopped
filtering `managed-mcp.json` stdio servers that use `${VAR}` only in `env`,
so "one your allowlist left out now loads on upgrade" (2.1.305) -- the
remedy named is `deniedMcpServers`, which is a deny list replacing an allow
list. Three more: split-pane agent teammates did not inherit the tool deny
and `--tools` rules given on the leader's command line, a plugin could keep a
headless run going past `--max-turns`, Stop, or ended input by spawning
subagents (2.1.309, 2.1.304), and an organization's policy was not refreshed
until the hourly check after an API-key change at startup (2.1.304). Also
worth the audit: worktree isolation guards accepted locale-prefixed and some
arithmetic commands they should have refused (2.1.309), and `sed -i` now gets
the standard Bash prompt and "runs as written, not a simulated file-edit
preview", so it is not restored by `/rewind`.

Correction path: fail closed per key, not per block; an upgrade must not
widen a grant; every spawned session and teammate inherits the restriction;
an authority decision names the path the write
lands on, not the path the caller spelled; and a policy loaded from a cache
or a managed file is not trusted because it parsed.

## Invalidation

Re-verify when Claude Code or Codex publish a new compaction survival table,
when the MCP spec changes tool-list caching semantics, if `onFailure` stops
defaulting to `"continue"`, and if any client publishes a tool-descriptor
equivalent of SEP-2640's content-bound approval. Re-verify idle compaction's
threshold and idle period, and whether it reaches non-interactive runs. Also
re-verify if auto memory changes its default or its index limit, and watch
whether the Agentic AI Foundation publishes the skills security guidance its
roadmap names.

Also re-verify whether the Skills extension leaves Beta, whether any host in
the client matrix implements it, and whether `claude_code.safety_event` is
restored or removed from the monitoring page; the two now disagree.

Not re-verified on 2026-11-02: every arXiv entry here (arxiv.org unreachable
for a fifth week, on the container proxy and the fetch tool alike), the Pillar
and METR posts, and modelcontextprotocol.io. The MCP facts above were read
from the specification and `ext-skills` repositories' raw files on GitHub, and
the CVE records from the CVE Project's raw JSON; vendor security blogs and the
NVD remain unreachable, so a CVE can only be verified here when a search
surfaces its ID.
