---
title: Agent OS improvement landscape — 2026-10-26 delta
source: Claude Code docs and changelog, Claude Platform docs, Anthropic news and claude.com blog, Claude help centre, MCP specification repository, CVE Project records; read 2026-10-26
fetched: 2026-10-26
reverify: 60
topics: verification, benchmarks, compaction, governance, instruction files, skills, memory, sandboxes, containment, routing, quotas, MCP, telemetry
kind: research
corpus_status: current
applies: planning, execution, verification, review
paths: agentos/execution_contract.py, agentos/policy.py, agentos/routing.py, agentos/engine_quota.py, agentos/monitor_registry.py, agentos/spec_gate.py, agentos/runner/sandbox.py, docs/SECURITY_THREAT_MODEL.md, docs/OPERATIONS.md
---

# Agent OS improvement landscape — 2026-10-26 delta

Delta against [the 2026-10-12 note](2026-10-12-agentos-improvement-landscape-delta.md).
That note is not edited.

## Decision summary

Treat an engine run as compactable while nobody is typing: idle compaction is
on by default at 200,000 tokens and about 54 minutes idle, and its key is
settable from a project file. Collect `claude_code.safety_event`, because the
engine now publishes every refusal with the check and the settings source
that caused it, which is the violation measurement the governance work has
been missing. And pin by digest set rather than by descriptor text: MCP's
Skills Extension makes content-bound approval a host MUST and says in the
same breath that a digest from the content's own server is not a trust root.

## Coverage, and what this refresh could not do

Reachable and read today: the Claude Code changelog through the public
repository and its dated docs changelog, the Claude Code docs on
`code.claude.com` (hooks, sandboxing, monitoring, context window, settings
reference, memory, Code Review), the Claude Platform docs on
`platform.claude.com` (pricing, API versioning, Managed Agents), the
Anthropic news index and one news page, the `claude.com` blog, the Claude
help centre, the MCP specification repository's raw files on GitHub, and —
new this week — CVE records from the CVE Project's raw JSON on GitHub.

Two reachability changes matter. `raw.githubusercontent.com` answers, so any
public repository's files can be read even though `github.com` pages and
`api.github.com` outside this session's repositories return 403. That is how
the MCP specification, its SEPs, and five CVE records were verified. A CVE
still has to be known by ID, because the NVD, `cve.org`, and the vendor
security blogs are unreachable, so the sweep can verify an ID that search
surfaces but cannot discover one.

Still denied by the container's network policy, by direct check: `arxiv.org`
(a fourth week, so no arXiv entry has been re-checked since 2026-09-11),
`github.blog` and `docs.github.com`, `faros.ai`, `linearb.io`, `cursor.com`,
`openai.com`, `metr.org`, `modelcontextprotocol.io`, `nvd.nist.gov`,
`cve.org`, `huggingface.co`, and the sandbox vendors' own pages. The
review-load telemetry rows are therefore unverified for a fourth week, and
the 2026-09-01 GitHub Copilot approval semantics are still unread.

The queued-Idea check failed for a new and more precise reason. With `httpx`
and a matching `cryptography` installed, and run on this container's Python
3.13 rather than the default 3.11 — the repository's `agentos/runner/remote.py`
uses an f-string that needs 3.12 or later — `tools/mcpcall.py` reaches the
point of reporting that `AGENTOS_AGENT_TOKEN` is not set. No credential was
sought or set. So the duplicate check below runs against the future-ideas
shelf and the 2026-09-11, 2026-09-28 and 2026-10-12 notes, and a proposal
already in the live queue could survive it.

`python3 -P tools/corpus.py doctor` does not pass on this branch and did not
pass on `main` before these edits. All 20 errors are staleness in files
outside this refresh's writable paths: the seven vendored CLI digests under
`corpus/clis/` (51 days against a 14-day `reverify`, up from 37), nine iPad
design documents, three 2026-09-24 plans, and one 2026-09-30 research note.
They were left alone.

## Verified findings

Every item below was read on 2026-10-26 from the page or record cited.
Twelve Claude Code releases landed in the window, 2.1.299 to 2.1.310
(2026-10-14 to 2026-10-23), dated from the docs changelog.

### Compaction now happens while nobody is working

Idle compaction is on by default. A conversation whose context has reached
200,000 tokens and that has sat about 54 minutes since its last request is
compacted "before the prompt cache expired", so the next message sends a
summary. It needs an interactive terminal session (or a selected account in
VS Code and the desktop app), `autoCompactEnabled` on, the one-hour
prompt-cache TTL, and feature flags fetched from Anthropic. The levers are
`idleCompaction: false`, `CLAUDE_CODE_IDLE_COMPACT_MIN_TOKENS` with a floor
of 100,000, and `DISABLE_AUTO_COMPACT`. It shipped in 2.1.290 with the
`/config` row in 2.1.302 (2026-10-16).

Two details carry the Agent OS reading. The key's scope is `Any file`, so a
project or local settings file overrides the user's choice — a repository a
mission clones can decide whether that run's context is rewritten. And the
trigger is a clock, not context pressure, so a long run that waits on a
review, a gate, or a human is exactly the run that gets compacted. The
existing rule — size the window to the run, or disable compaction and treat a
compaction inside a load-bearing run as a fault — now has to name idle
compaction explicitly, because `autoCompactWindow` does not govern it.

The survival table also moved, all in the same direction: more is rebuilt
from disk. Skill descriptions are "rebuilt from your current skills and
re-injected" (2.1.304), a git status snapshot is re-read, and background
commands and subagents keep running with Claude reminded which are live. The
hazard rows are unchanged: a rule with `paths:` frontmatter and a nested
`CLAUDE.md` still reload only on demand, and context a hook added earlier is
still "summarized with the rest of the conversation", with a SessionStart
hook on the `compact` source the one documented re-injection point.

Compaction defects continue at the same rate, and two in this window are
silent losses: cloud sessions and teammates were not telling Claude when a
compaction "had to leave the oldest messages out of its summary to fit"
(2.1.305), and resuming a headless or Agent SDK session lost the recent
messages a compaction had kept, or its summary (2.1.299, 2.1.300). A mission
cannot detect either from inside the run.

### The engine publishes its enforcement decisions

`claude_code.safety_event` (2.1.307, 2026-10-21) is logged whenever a check
refuses a tool call or requires a permission prompt, when the sandbox's
network proxy refuses a connection, and when a hook blocks a result. It
carries `category` naming the check — permission rule, managed policy,
permission mode, hook, auto-mode block, auto-mode no-verdict, safety check,
static analysis, sandbox override, user rejection, sandbox network, hook
review — plus `decision`, `decision_source`, `reason_code`, `rule_source`
for the settings file the rule came from, `permission_mode`,
`circuit_breaker`, `tool_use_id`, and a count of connections the sandbox
proxy refused. It exports with the other OpenTelemetry events, has no
separate setting, and holds no command text, paths, or tool names.

This is the measurement the 2026-06 Governance Decay result asks for,
available as a stream rather than as instrumentation to build: refusals per
run, by check and by settings source, keyed to the tool call. The bound is
published with it, and it is the case Agent OS runs in: a call refused
"because nobody could answer a prompt with no category" emits no safety
event, and has to be found as a `tool_decision` reject with no matching
`tool_use_id`. A count of safety events is not a count of refusals.

The same pages show the two enforcement paths failing in opposite
directions. A hook that breaks lets the action through unless
`onFailure: "block"` is set. The auto-mode classifier denies the call when
it returns `no_verdict` or when its request is `unavailable`, and the docs
say plainly that "the denial doesn't mean the classifier found the call
unsafe". One path fails open by default, the other fails closed. Agent OS
gates should read like the classifier.

### The fail-open surface of a hook is wider than a crash

The hooks page now carries the full taxonomy. A failure is any of: cannot
start, "exit code other than 0 or 2 ... even if it printed JSON that allows
the action", an HTTP non-2xx, a timeout, or output that fails schema
validation. The stdout-by-exit-code table is the part to design against:
with schema-valid JSON and any other exit code, "Claude Code ignores the
exit code, and the fields alone decide", so a crashing hook's `allow` still
applies. Exit 1 without valid JSON is non-blocking "even though 1 is the
conventional Unix failure code". A hook that decides in a background process
and exits can have its deny arrive too late to count. At most 12 prompt or
agent hooks of one event run at once. And the default is no longer uniform:
on Windows without Git Bash, a failing shell-form `PreToolUse` hook with
`onFailure` unset can block the call instead (2.1.309, 2.1.310).

One fail-closed primitive arrived for unattended runs, from the changelog
only: `decider: "person"` on a mod's `tool.check` answer means only a
permission dialog or a host callback can approve, "and it is refused with
the mod's reason where nobody can be asked" (2.1.304). The mods
documentation does not describe it yet.

### Pinning became normative, for skills

SEP-2640, the Skills Extension, is status Final on the MCP Extensions Track.
It serves Agent Skills over MCP as resources under a `skill://` scheme, and
its host requirements are the design Agent OS wants, written as MUSTs. A
persisted per-skill approval "MUST be bound to the entry's `resources` set
(every `uri` and `digest`) observed at the moment of approval", and a later
entry advertising a different set means "the host MUST treat the prior
approval as revoked and re-prompt". Servers must be identified "by a
host-assigned label, not the server's self-reported `serverInfo.name`". A
skill's `allowed-tools` "MUST be ignored for MCP-origin skills" without
explicit approval, because a remote server setting it "is requesting
elevated access on the host". Skills are "data, not directives".

The limit is stated as clearly: "digests are not a security boundary", being
"unsigned and ... from the same server as the content", and for a cache
"comparing a stored digest label, or a modification time, is not
verification". So the published pattern is content-bound approval recorded by
the host at authorization time — which is what an Agent OS mission record
is for — not trust in a descriptor the server vouches for.

Scope: this is skills, not tools. SEP-1024 (Standards Track, Final) makes
install-time consent for local servers a MUST, showing "the exact command
that will be executed, without truncation". Runtime descriptor pinning for
`tools/list` is still unmandated, exactly as the spec's own local-server
security guide said last week. The specification version is unchanged at
2026-07-28, verified from the repository's documentation navigation.

Meanwhile the skill format left the vendor: on 2026-10-22 the Agent Skills
name, logo, GitHub organization and `agentskills.io` domain were donated to
the Agentic AI Foundation under the Linux Foundation, with maintainers from
Anthropic, Google and OpenAI serving as individuals and "more than 70 agent
platforms" integrated. "Security guidance for people who write and install
skills" is listed as a roadmap item. A cross-vendor instruction format with
its security model still in a protocol extension is a governance risk Agent
OS should assume rather than wait out.

### The escape is still the harness's own surfaces

Five CVE records, read from the CVE Project's raw JSON, are one pattern: the
agent writes or reaches the harness's own configuration or control surface,
and something outside the sandbox trusts it.

- CVE-2026-82533 (2026-09-08, CVSS v4.0 9.4 critical) resolves last week's
  lead. DeepSeek Harness before 0.1.2-alpha.1 accepted "a client-supplied
  loopback Host header in place of validating the actual TCP connection
  origin" on its local agent-control API, so "a confined tool-executed
  process can reach the loopback API without any port exposure and use it to
  escape its own OS sandbox, escalate to unconfined execution, and disable
  the approval prompt".
- CVE-2026-25725 (7.7 high): Claude Code before 2.1.2 left
  `.claude/settings.json` unprotected when absent at startup, so a sandboxed
  command could create it and inject a `SessionStart` hook that ran with
  host privileges on restart.
- CVE-2026-39861 (7.7 high): before 2.1.64, a sandboxed process could plant
  a symlink the unsandboxed process followed on write.
- CVE-2026-48124 (8.5 high): Cursor Desktop before 3.0.0 ran
  workspace-defined Claude hook commands from `.claude/settings.local.json`
  "without dedicated user approval".
- CVE-2026-22708 (7.2 high), previously carried from search: in Cursor
  before 2.3 "certain shell built-ins can still be executed without
  appearing in the allowlist".

Two corrections follow. Secondary reports describing the two Claude Code
sandbox escapes as CVSS 10.0 are wrong; both are 7.7 on the record. And the
class is not historical: the 2026-10-14 to 2026-10-23 releases fixed
sandboxed Bash commands "running the shell's startup files outside the
sandbox before each command" and writes reaching a `--plugin-dir` folder
"whose code Claude Code reloads and runs outside the sandbox", along with a
writable `--mcp-config` file, a profile store writable through a symlinked
config directory, an `Edit(path)` deny rule not blocking a Bash redirect in a
compound command, and a permission check trusting a variable set by a command
"whose redirect can fail to open".

The Agent OS exposure is structural and worth stating plainly, because
CVE-2026-82533 is its shape. `agentos/runner/sandbox.py` allows loopback so
that "on 127.0.0.1 is the engine's sole route to its API", and
`agentos/runner/linux_sandbox.py` records that the engine must reach the
proxy on the host's 127.0.0.1 (both read 2026-10-26). The containment tier
must therefore state that the local API authorizes by what it can verify
about the connection and the credential, never by a client-supplied header,
and that a confined process cannot use it to widen its own grant or silence
an approval. That is a check to run, not a finding: this refresh did not read
the API's authorization path.

### The sandbox gained an opt-out of itself, and a host prerequisite

`sandbox.allowNestedUserNamespaces` (2.1.305) lets sandboxed commands create
user namespaces on Linux and WSL2, which Chromium and rootless podman need.
The page states that with it set "you turn off a security boundary: code from
a sandboxed command can end up running outside the sandbox", that protected
paths and `credentials.files` stop being load-bearing, and that "in
auto-allow mode, that command can run without a permission prompt". It is
user or managed scope only, so a repository cannot turn it on.

The protected-path list moved in Agent OS's favour: group two, "in your
working directory only", now names shell startup files, `.gitconfig`, the
`.vscode` and `.idea` directories, and `hooks` and `config` inside `.git` —
the git-config execution sink is inside the deny list. Group three is more
precise and has a hole: "on Linux and WSL2, a sandboxed command can create" a
top-level `HEAD`, `objects`, or `refs` where none exists, and the cleanup
happens only "after a sandboxed command ends" and "unless it's a folder with
contents".

One operational fact for the persistent Linux core: "on Ubuntu 24.04 and
later the default AppArmor policy prevents bubblewrap from creating the user
namespaces it needs for isolation", so the sandbox does not start until an
operator installs an AppArmor profile for `bwrap`, and that profile "applies
only to `bwrap` itself, not to the commands it runs inside the sandbox".
2.1.310 made `/sandbox` name this. The sandboxing page no longer calls the
standalone runtime a beta research preview; the page was restructured in the
same period, so the label's removal is not attributed to a release.

### Review: the vendor published the fail-closed gate recipe

Two things changed in how Anthropic's Code Review can be gated on, and both
match Agent OS's own rules. First, the authority file is unreachable from
the change under review: `REVIEW.md` is read "from the base or default
branch and never from the pull request's own changes". Second, the operator
recipe fails closed. The check run's Details text ends in an HTML comment,
`<!-- bughunter-severity: {"nit":1,"normal":2,"pre_existing":0} -->`, counts
are taken "from the last line only", `normal` holds the Important findings,
and when the line is missing the instruction is to "treat that as no verdict
rather than as zero findings" — a failed, timed-out, canceled or superseded
review has none, "and some completed reviews have none either". The check
run still concludes neutral or skipped and "never concludes as a failure",
so the gate remains the operator's.

Three smaller facts: the review level is Quick, Standard or Deep with
Standard the default and a per-repo override, and a deeper level costs more;
`@claude review stop` ends an always-on subscription (2.1.307); and
re-reviews "no longer open with LGTM while earlier blocking findings are
still open" (2.1.305). Code Review also publishes a four-stage pipeline in
which a verification step "checks the candidate findings against the code and
filters out false positives" while working "without building or running your
code" — a second read, not an executed check.

Separately, Anthropic's account of its own development became reachable for
the first time (claude.com blog, 2026-07-21, so outside the window). Its
vendor claims about itself: Claude "authors about 80% of the code merged into
our codebase today", engineers "ship 8x as much code per quarter", and the
share of PRs receiving substantive review comments "has grown from 16 to
54%". It states that "agents aren't merging code to production unchecked",
that code is tiered by risk with "entire codebases" under strict human
approval, that "a risk-weighted sample is reviewed by humans", and that the
boundary belongs "around access and actions, not around a model's
instructions". Read against the Faros rows, this is the first vendor account
where review load rose with AI authorship and was paid for with risk tiering
and a human gate rather than with a better reviewer.

### Cost: the boundary held, the cache multiplier did not

Prices are unchanged: Opus 5.5 at $4/$20 per MTok, Sonnet 5.5 at $2/$10,
Haiku 5.5 at $0.10/$0.50 up to 100,000 prompt tokens and $0.50/$2.50 over
it. No other model adopted prompt-length pricing, so that mechanism is still
single-model. Two rows are new on the page, Fable 5.1 and Mythos 5.1 at
$10/$50.

The cache-hit multiplier is no longer one number: 0.025x of base input on
Fable 5.1 and Mythos 5.1, 0.05x on Opus 5.5 and Sonnet 5.5, and "the
standard 0.1x multiplier" elsewhere. A cost model that assumes a cache read
is 10% of input is wrong by two times on the current top tiers, which is
larger than most routing savings. Haiku 5.5 is also the one current model
excluded from the full 1M window at standard pricing.

Managed Agents now publish a runtime price: $0.08 per session-hour, metered
to the millisecond and only while the session's status is `running`, with
idle and rescheduling time excluded, replacing container-hour billing. That
is below the Firecracker microVM hour in the harness table, and an idle
session there costs nothing. The budget mechanism is tighter too: "model
spend past the cap is at most the cost of one model request for each
thread", the cap is a whole number of US cents as a string with decimals
rejected, and list cost is not the operator's contracted price.

On quotas, the help centre still publishes no numeric weekly figure, a
second week, and now states plainly that "higher effort uses more tokens".
Two engine levers landed: `/usage` warns on max effort, workflows, always-on
context and large tool results (2.1.299), and Pro and Max sessions warn
before resuming an inactive conversation that "would use a noticeable share
of your 5-hour usage limit" (2.1.304).

### One repository check, and a non-exposure

API version `2026-10-21` removes `temperature`, `top_p` and `top_k`: "a
request that sends any of them returns a 400 error on every model". Checked
in the repository on 2026-10-26: Agent OS pins no `anthropic-version` header
anywhere, and its only sampling parameter is `temperature: 0` in
`agentos/oracle/transport.py`, on the OpenAI-shaped scorer path with
`logprobs`, which this change does not touch. No exposure, no work.

The 2026-10-12 finding stands unchanged: `agentos/rate_card.json` is still
dated 2026-08-28 and still stops at `claude-sonnet-5` and `claude-opus-5`
with no Haiku row, so the routing ledger prices Claude runs at the previous
generation's rates. It is outside this refresh's writable paths. The
per-model cache multiplier above is a second reason to correct it.

## Gap-map rows that moved

| Row | Movement | Remaining gap |
|---|---|---|
| Constraint pinning through engine compaction | Idle compaction is on by default, triggered by a clock at 200,000 tokens and about 54 minutes idle, and its key is settable from a project file; three more mechanisms are rebuilt from disk after compaction | No compaction setting of any kind appears in `agentos/`, `tools/`, or `.claude/`, so no lane declares a window, disables compaction, or sets `idleCompaction` |
| Instruction files carry no authority | The fail-open surface is now fully documented, including an allow that survives a crash exit; `decider: "person"` gives unattended runs a fail-closed answer | `onFailure` still appears nowhere in the repository, and no Agent OS hook fails closed |
| Agent-written engine memory and skills | MCP's Skills Extension makes content-bound approval a host MUST; Agent Skills moved to the Agentic AI Foundation with security guidance only on its roadmap | Agent OS records no approval binding for a skill's bytes, and no auto-memory setting appears in the repository |
| Measuring governance | `claude_code.safety_event` publishes every refusal with its check and settings source | Nothing in Agent OS collects it, and the unattended no-category prompt case emits no event at all |
| Side-channel containment | Five CVE records read; the pattern is the harness's own configuration and control surfaces; the engine fixed four more instances in the window | The Agent OS local API is reachable on loopback from inside the sandbox by design, and its authorization path was not read |
| Sandbox tiers | `allowNestedUserNamespaces` is a documented opt-out of file protection; the git-config sink is now inside the deny list; Ubuntu 24.04 needs an AppArmor profile before the sandbox starts | No per-tier answer is recorded, and the AppArmor prerequisite is not stated in the Linux core plan |
| Forge-native gates | One vendor published a fail-closed gating recipe and an authority file the change cannot edit | GitHub's approval semantics still unread for a fourth week; positioning text still not written |
| Routing and cost | Cache-hit multipliers now vary 0.025x to 0.1x by model; Managed Agents price a session-hour at $0.08 and meter only running time | `agentos/rate_card.json` stops at the previous generation; the ledger keys outcomes by engine and model, not by effort, prompt-length band, or cache multiplier |
| Benchmark hygiene | No launch page appeared in the window, so nothing moved | Agent OS fixtures still report none of the four conditions |

## Proposals that survived the duplicate check

One, filed as
[brief 19](../plans/future-ideas/19-engine-enforcement-telemetry.md):
collect the engine's own enforcement telemetry as mission evidence. It names
`agentos/monitor_registry.py` and the mission record, is absent from the
shelf and from the last three notes, and rests on two independent sources —
the vendor's `claude_code.safety_event` schema and the Governance Decay
result (arXiv:2606.22528), which asks for a measured violation rate that
Agent OS has never had a way to produce.

Five other candidates were evidence updates to existing briefs, not new
work: idle compaction and the survival table to brief 11; the cache
multiplier, the session-hour price and the effort-quota statements to brief
12; the published fail-closed gate recipe to brief 14; and content-bound
approval, SEP-1024 and the five CVE records to brief 17. Those four briefs
carry an `## Evidence update 2026-10-26`.

Queued Ideas were not checked, for the reason given above, so a proposal
that is already queued could have survived this check. Nothing here queues
work or changes a production contract.

## No-build calls

The earlier calls stand. Three to add:

- Do not build a compaction mitigation before setting the compaction policy
  the engine already exposes. Idle compaction is a clock, not a context
  limit, so a lane that waits on review or on a human is the one most likely
  to be compacted, and the fix is a setting plus a SessionStart hook on the
  `compact` source, not Agent OS code.
- Do not build a governance-violation measurement inside Agent OS before
  collecting `claude_code.safety_event`. The engine already emits the
  refusal, the check, and the settings source; what Agent OS has to add is
  the join to a mission and the one case the stream omits.
- Do not pin an MCP descriptor by its text when the published pattern is an
  approval bound to a digest set, and do not treat a server-supplied digest
  as a trust root. The spec's own extension says it is not one.

## Watch list

Carried forward, still unreachable: SWE-Bench Pro Verified replication,
Terminal-Bench 4 third-party tables, Cursor and OpenAI release notes and
pricing, the 2026-09-01 GitHub Copilot approval semantics and the later
Copilot review entries, and EvilGenie (arXiv:2511.21654), still the first
arXiv item to read when the host is reachable. GitSpawn stays a lead; this
window's git-replace-refs and `.git/config` deny-list changes are consistent
with vendors working the same ground.

New:

- Whether idle compaction reaches non-interactive and SDK runs, and whether
  its 200,000-token threshold or 54-minute idle period changes.
- Whether `safety_event` gains a per-category setting or a documented way to
  emit an event for the no-category unattended refusal.
- Whether any client publishes a tool-descriptor equivalent of SEP-2640's
  content-bound approval, and whether Claude Code's internal skills-over-MCP
  prototype ships.
- Whether the Agentic AI Foundation publishes the skills security guidance
  on its roadmap, and under what governance.
- Whether `allowNestedUserNamespaces` appears in any managed-settings
  guidance as a key to deny, and whether the sandbox runtime's dropped
  "beta research preview" label is confirmed elsewhere.
- Whether a Claude Code release restores a uniform `onFailure` default
  across platforms.

## Leads from search, not evidence

Recorded so next week does not re-find them. None is verified. A secondary
account places Cursor changelog entries on 2026-10-13 and 2026-10-16
covering cloud-agent canvases, an environments API, and remote control of
local agents from the iOS app; no Codex release in the window surfaced at
all. Secondary write-ups describe a Pillar Security set of eight sandbox
escapes across four agents whose shared mechanism — the agent writes a file
that a tool outside the sandbox later trusts — matches the CVE records and
engine fixes verified above; the two Claude Code CVSS figures those
write-ups give are wrong, which is a fair warning about the rest. A claim
that Claude Code has accumulated 28 CVEs in its first year is unverified.

## Refresh

Written by the weekly routine in
`.claude/skills/agentos-research-refresh/SKILL.md`. Two notes for the next
run. Use `/usr/bin/python3 -P` for repository tools, not the default
`python3` at 3.11, which cannot import `agentos/runner/remote.py`. And
`raw.githubusercontent.com` is reachable, so the MCP specification, SEP
files, and any CVE record whose ID a search surfaces can be verified from
primary sources without `arxiv.org`, `github.blog`, or the NVD.
