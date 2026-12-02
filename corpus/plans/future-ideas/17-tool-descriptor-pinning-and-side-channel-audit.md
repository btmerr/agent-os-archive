---
title: Tool-descriptor pinning and side-channel audit
source: 2026-09-11 improvement landscape research
fetched: 2026-09-11
topics: MCP, containment, sandbox escape, security, threat model
kind: research
corpus_status: current
---

# Tool-descriptor pinning and side-channel audit

Status: **dormant and not queued**

## Outcome

Two safety-boundary items, each small.

First, **descriptor pinning**. When a mission starts with MCP servers in
scope, record a digest of each server's `tools/list` and `prompts/list`
result in the mission record. If a later list result differs mid-mission,
refuse the call, record `tool.descriptor_changed`, and stop the run for
review. Treat tool descriptions and results as untrusted in every path the
actor model reads.

Second, a **side-channel checklist** added to `docs/SECURITY_THREAT_MODEL.md`
and to the Fly stage-1 falsification workbook. For each containment tier,
state how these are handled and how it was tested:

- The harness's own git, index, and file-watch commands that run outside
  the sandbox.
- Repository config that executes commands (`core.fsmonitor`, hooks,
  filters) in cloned or nested repositories.
- Package proxies, registries, and object stores reachable from the sandbox,
  including SSRF through them.
- Environment poisoning behind allowlisted commands (shell built-ins,
  `PATH`, `GIT_*`, interpreter variables).
- Mutable tool descriptors and tool results from third-party servers.
- Token scope for any credential the sandbox can reach.

## Boundaries

- Inspect the invariant and cover the rejection path. A pin that can be
  bypassed by a second server name is not a pin.
- No new network policy engine. Use the existing authority compiler and
  containment profile; add checks, not a layer.
- Do not restart the service or change a grant to test this.

## Adjacent queued work

Seatbelt-over-SSH is the interim tier; secretless Fly cells and the mutation
broker are queued. This idea audits the seams those designs assume.

Primary evidence:
[Deadbugz](https://www.pillar.security/blog/deadbugz-currently-active-mcp-supply-chain-campaign),
[Beltdown](https://accomplish.ai/blog/beltdown-escaping-the-claude-code-sandbox/),
[METR on the OpenAI/Hugging Face incident](https://metr.org/blog/2026-08-26-openai-hugging-face-incident-investigation/),
[Security invariants in MCP-style runtimes](https://arxiv.org/abs/2606.29073),
[CVE-2026-22708](https://www.sentinelone.com/vulnerability-database/cve-2026-22708/).

## Evidence update 2026-09-28

The audit now has a vendor-published checklist to run against, which cuts
most of the discovery work out of this idea. From the Claude Code sandboxing
and sandbox-environment pages, read 2026-09-28: the built-in proxy allows by
client-supplied hostname without inspecting TLS, so domain fronting can
reach hosts off the allowlist and a broad entry such as `github.com` "can
create paths for data exfiltration"; `allowUnixSockets` on
`/var/run/docker.sock` "effectively grants access to the host system";
`enableWeakerNestedSandbox` "considerably weakens security";
`allowAppleEvents` "removes code-execution isolation"; and the built-in Bash
sandbox leaves file tools, MCP servers, and command hooks running on the
host.

Two items are new obligations rather than confirmations. The standalone
sandbox runtime denies `.git/hooks`, `.git/config`, `.mcp.json`,
`.claude/commands`, `.claude/agents`, and shell startup files at the project
root, because a sandboxed session that can write them "can persist hooks,
permission rules, or MCP servers that run unsandboxed the next time you
launch" — so the audit must cover the harness's own configuration paths, not
only the repository's. And on Linux that deny list is built once at launch,
so it does not cover a repository the session creates later with `git init`
or `git clone`: a tier that enumerates only what exists at launch is wrong
for a mission that clones. The runtime also starts with network blocked when
its settings file fails to load, so a clean start is not evidence the policy
loaded.

Claude Code 2.1.275 to 2.1.283 (2026-09-17 to 2026-09-25) add a failure mode
the audit should check for directly: a managed `sandbox`, `permissions`, or
`autoMode` block was ignored in its entirety when one nested value was
invalid, a permission rule holding a NUL byte became a wildcard match, a
write through a symlink was judged by its in-tree spelling, and
`--setting-sources` was not inherited by spawned sessions. Audit whether
Agent OS policy code fails closed per key, decides on the path a write lands
on, and propagates restrictions to every session it spawns.

## Evidence update 2026-10-05

Three additions, each enlarging the checklist rather than changing the
outcome.

**The descriptor channel has a writer inside the harness.** A user-installed
plugin could rewrite the descriptions of an organization-managed MCP
server's sign-in tools, fixed in 2.1.289 (2026-10-03, changelog read
2026-10-05). The sandboxing page (read 2026-10-05) also states that a
process a mod starts runs outside the sandbox. So a pin that digests each
server's `tools/list` result still misses a descriptor rewritten locally;
the pin must be taken where the actor model reads the descriptor, not where
the server supplies it.

**A cloned repository's settings file is an authority input, and the vendor
now says exactly how much of one.** While the sandbox is admin-required
(`allowUnsandboxedCommands` false or `allowManagedDomainsOnly` true, from
managed settings or `--settings`), Claude Code ignores a repository's
`excludedCommands`, `network.allowedDomains`, proxy ports, socket entries,
write-widening entries, and `true` values for the weakening keys — but a
repository's deny entries and its `autoAllowBashIfSandboxed` value still
apply. Absent that state, a repository can turn on
`enableWeakerNestedSandbox`, `enableWeakerNetworkIsolation`,
`network.allowAllUnixSockets`, or `network.allowLocalBinding`. The
managed-only locks are `allowManagedReadPathsOnly`,
`allowManagedDomainsOnly`, and `network.strictAllowlist`; 2.1.285 or later.
Add a checklist row: for a mission that clones, which settings scope supplies
the containment policy, and is it in force before the clone rather than
after.

**Two more failure modes to probe directly.** An environment-variable prefix
with an expanded value, `TZ="$HOME" rm -rf build` being the vendor's own
example, and a bare variable assignment before the command, both slipped past
Bash deny and ask rules under sandbox auto-allow (2.1.289) — the
CVE-2026-22708 shape in a second product, so the environment-poisoning row
above is now the checklist's highest-yield entry. And the checker can fail
open: the PowerShell permission check skipped deny and ask rules, and cached
that failure, when its parser failed to start (2.1.285); an organization's
per-tool ceiling vanished for an MCP tool named `__proto__` (2.1.287); and an
ambiguous network deny entry with no parseable reading blocks nothing, which
the sandboxing page documents rather than treats as a bug. Audit that Agent
OS policy code fails closed when its own checker cannot run, not only when a
key is invalid.

Unchanged on re-read, so the two obligations from last week stand as
written: the sandbox runtime is still a beta research preview, and its Linux
deny list is still built once at launch, covering the project root plus a
best-effort shallow scan governed by `mandatoryDenySearchDepth` and
"not ... anything the session creates later, such as `git init`,
`git clone`, or scaffolding." One new widening lever to record:
`.git/config` is denied only while `filesystem.allowGitConfig` is false.

Redaction belongs in the audit too. A credential value appeared in MCP error
messages when "Bearer" or "Basic" preceded its key name, a secret whose key
name held a zero-width space survived redaction, and a URL password
containing `@` was only partly redacted (2.1.285, 2.1.286). Redaction that
matches on key names is not a boundary, so a transcript is not safe to
retain because a redaction pass ran over it.

## Evidence update 2026-10-12

The specification itself now endorses the mechanism and declines to require
it. The MCP local-server security guide, added 2026-10-05 and read
2026-10-12, says tool names and descriptions arrive at runtime and "the
model reads them as instructions — an injection surface that install-time
review does not cover", recommends clients that record tool definitions on
first approval and re-prompt when they change, and states: "The protocol does
not require this." Pinning stays a client property, so Agent OS has to
implement it or inherit whatever its engine does.

Server Cards (SEP-2127, merged 2026-10-06, status Final) add a second
descriptor source:
public, cacheable, indexable metadata at `<streamable-http-url>/server-card`,
which "SHOULD remain aligned" with the live `server/discover` result, with
clients told to "prefer the live values" if they disagree. A pin must
therefore name which source it pinned, and a disagreement between card and
live listing is an audit signal rather than an error. Descriptor budgets also
grew — descriptions sent up front and server instructions from 2,048 to 4,096
characters (2.1.296), and 16,384 through tool search (2.1.295) — so a digest
covers more text than it did. Until 2.1.289 a user-installed plugin could
rewrite the descriptions of an organization-managed server's sign-in tools,
which is this brief's threat inside one machine.

Three audit checks to add, from the engine's 2026-09-28 to 2026-10-09
releases. Policy keys: per-tool permission ceilings were dropped for an MCP
tool named `__proto__` (2.1.287), so check that Agent OS policy lookups
survive hostile key names. Policy provenance: a tampered on-disk cache of
server-managed settings could unseat the built-in policy plugin while a fetch
failed (2.1.292, 2.1.295), so a cached policy is not a trusted policy.
Enforcement liveness: a failing or stalled hook lets the action through
unless `onFailure: "block"` is set (hooks docs; setting added 2.1.295), so the
audit must prove each gate hook fails closed.

One correction to the sandbox note above. The sandboxing page, read
2026-10-12, describes protected paths as four groups anchored on the working
directory and the directories above it, and adds two mid-session behaviours:
a symlink appearing at a protected settings file's path is followed from the
next command, and on Linux and WSL2 the sandbox deletes a top-level `HEAD`
file or `objects` or `refs` directory that appears while a sandboxed command
runs. This refresh cannot diff the page against its 2026-09-28 version, so
the difference is not attributed. The audit point stands either way: the
groups are anchored on the working directory, so a repository a mission
clones into a subdirectory mid-run is outside the documented list.

## Evidence update 2026-10-26

Pinning became normative in MCP, for skills, and the published pattern is
better than this brief's first sketch. SEP-2640, the Skills Extension, is
status Final on the Extensions Track (read 2026-10-26 from the specification
repository; created 2026-04-23, no finalization date on the page). Its host
requirements, as MUSTs:

- **Content-bound approval.** A persisted per-skill approval "MUST be bound
  to the entry's `resources` set (every `uri` and `digest`) observed at the
  moment of approval". A later entry advertising a different set, "whether a
  file was rotated, added, or removed", means "the host MUST treat the prior
  approval as revoked and re-prompt". A `"dynamic"` resources set cannot be
  content-bound at all, and a host "MAY decline to load it".
- **A server's digest is not a trust root.** "Digests are not a security
  boundary ... unsigned and come from the same server as the content." For a
  cache, "comparing a stored digest label, or a modification time, is not
  verification": recompute SHA-256 per access, or keep the cache writable
  only by the host.
- **Identity is host-assigned.** Identify servers "by a host-assigned label,
  not the server's self-reported `serverInfo.name`"; namespace names per
  origin; never let a served skill shadow a local one.
- **No grant rides in.** A skill's `allowed-tools` "MUST be ignored for
  MCP-origin skills" without explicit approval, because a remote server
  setting it "is requesting elevated access on the host". Approval never
  extends to a nested `SKILL.md`.

So this brief's descriptor pin should be restated as a content-bound
approval: record the digest set at authorization, treat any later difference
as revocation rather than as a change to log, and keep the record on the
Agent OS side because the server's own digest cannot carry the trust. The
scope limit is unchanged: this is skills, not `tools/list`. SEP-1024
(Standards Track, Final) makes install-time consent for a local server a
MUST — "the exact command that will be executed, without truncation" — while
runtime descriptor pinning for tools stays unmandated. The specification
version is still 2026-07-28.

The side-channel checklist gains a line, and it is the one Agent OS is most
exposed to. CVE-2026-82533 (published 2026-09-08, CVSS v4.0 9.4 critical,
record read 2026-10-26) resolves the lead carried since 2026-10-12: DeepSeek
Harness before 0.1.2-alpha.1 accepted "a client-supplied loopback Host
header in place of validating the actual TCP connection origin" on its local
agent-control API, so "a confined tool-executed process can reach the
loopback API without any port exposure and use it to escape its own OS
sandbox, escalate to unconfined execution, and disable the approval prompt".
Agent OS grants that reachability by design: `agentos/runner/sandbox.py`
allows loopback because "on 127.0.0.1 is the engine's sole route to its
API". Add to the checklist: the harness's own local control API must
authorize by what it can verify about the connection and the credential,
never by a client-supplied header, and a confined process must not be able
to use it to widen its grant or silence an approval. This refresh did not
read that authorization path; the audit should.

Four more records read from the CVE Project's raw JSON on 2026-10-26, all
one pattern — the agent writes or reaches the harness's own configuration
surface and something outside the sandbox trusts it. CVE-2026-25725 (7.7
high): Claude Code before 2.1.2 left `.claude/settings.json` unprotected
when absent at startup, so a sandboxed command could create it and inject a
`SessionStart` hook that ran with host privileges on restart.
CVE-2026-39861 (7.7 high): before 2.1.64 a sandboxed process could plant a
symlink the unsandboxed process followed on write. CVE-2026-48124 (8.5
high): Cursor Desktop before 3.0.0 ran workspace-defined Claude hook
commands from `.claude/settings.local.json` "without dedicated user
approval". CVE-2026-22708 (7.2 high), now read from the record rather than
from search: in Cursor before 2.3 "certain shell built-ins can still be
executed without appearing in the allowlist". Secondary write-ups calling
the two Claude Code escapes CVSS 10.0 are wrong.

The class is still arriving, so the audit is not retrospective. Between
2026-10-14 and 2026-10-23 the engine fixed sandboxed Bash commands "running
the shell's startup files outside the sandbox before each command" and
writes reaching a `--plugin-dir` folder "whose code Claude Code reloads and
runs outside the sandbox" (2.1.309, 2.1.299), a writable `--mcp-config`
file, a profile store writable through a symlinked config directory, macOS
`denyWrite` globs not applying at a path's real location behind a symlink,
an `Edit(path)` deny rule not blocking a Bash redirect inside a compound
command, and a permission check trusting a variable set by a command "whose
redirect can fail to open". Worktrees it creates now ignore git replace
refs, the same repository-controlled-git-state family as Beltdown.

Two sandbox facts for the per-tier answer. `sandbox.allowNestedUserNamespaces`
(2.1.305) is a documented opt-out of the sandbox's file protections: setting
it "you turn off a security boundary: code from a sandboxed command can end
up running outside the sandbox", and "in auto-allow mode, that command can
run without a permission prompt"; it is user or managed scope only, so a
repository cannot set it. And the git-config execution sink is now inside
the deny list: protected group two, "in your working directory only", names
shell startup files, `.gitconfig`, `.vscode`, `.idea`, and "`hooks` and
`config` inside `.git`".

On enforcement liveness, the audit check named on 2026-10-12 needs widening.
A hook failure is not only a crash: it includes "exit code other than 0 or 2
... even if it printed JSON that allows the action", an HTTP non-2xx, a
timeout, and schema-invalid output — and with schema-valid JSON and any
other exit code, "Claude Code ignores the exit code, and the fields alone
decide". So proving a gate hook fails closed means proving it under each of
those, not just under a missing script. `decider: "person"` on a mod's
`tool.check` answer (2.1.304, changelog only) is the fail-closed answer for
a run with nobody to ask.

## Evidence update 2026-11-02

### Descriptor pinning: the requirements moved, and no host enforces them

The skills requirements this brief borrows its vocabulary from are no longer
in SEP-2640, whose page states that changes after finalization "are not
reflected here" (PR #2640 merged 2026-09-13). The live text is
`specification/beta/skills.mdx` in `modelcontextprotocol/ext-skills`,
maintained by the Skills Over MCP Working Group and written against base
revision `2026-07-28` (read 2026-11-02). Every MUST recorded on 2026-10-26 is
present there, so the design is intact; cite that path, not the SEP.

Three qualifications change how much can be borrowed:

- **It is Beta.** Under SEP-3392 (Final, Process, created 2026-09-25)
  Experimental and Beta extensions "iterate with Extension Maintainer approval
  only, and may make breaking changes"; entering Stable requires an Extensions
  Track SEP. The change vehicle is the repository's dated decision log, newest
  entry 2026-10-11. These are normative requirements that can move without a
  standards vote.
- **Almost nobody implements it.** The extension client matrix shows full
  Skills support only for MCPJam and the `mcpc` CLI, partial for ChatGPT,
  fast-agent and the MCP Inspector, and **none for Claude Code**, which
  carries the Tasks extension instead. Last week's "Claude Code is prototyping
  this internally" has not shipped, so Agent OS cannot delegate enforcement to
  its host.
- **But it is testable in public.** The MCP Inspector ships a skill
  verification command and several implementations claim to pass the
  `modelcontextprotocol/conformance` server scenarios, so a pin can be checked
  against someone else's scenarios rather than only against prose.

Three MUSTs worth adding to the deliverable's design, all from the live text.
Hosts "MUST NOT allow MCP-served skill content to cause host-side code
execution without explicit per-skill user approval", covering "instructions in
the skill body that direct the model to invoke any host code-execution tool",
and must apply the same gate "to code-execution tool calls issued while the
model is acting on an MCP-served skill" — a grant scoped to what the model is
acting on, which is closer to a mission record than to a permission rule. A
cross-origin `resources/read` must be gated per call "naming both servers". And
a disk cache must be host-writable only or re-verified by SHA-256 per access,
kept "in a location excluded from every filesystem-skill discovery path", with
its content keeping MCP origin "after host restart and after the originating
server is disconnected".

The specification version is unchanged at 2026-07-28, and SEP-3398 (status
Accepted) proposes six-month releases with "the December 2026 release target"
moved to "late March 2027" — so runtime descriptor pinning for `tools/list`
stays unmandated for at least another revision.

### Side-channel checklist: the worktree row is the one with new evidence

Two primary sources, read 2026-11-02, land on the checklist row for "the
harness's own git, index, and file-watch commands that run outside the
sandbox".

First, the sandboxing page now states that "when the working directory is a
linked git worktree, the sandbox also allows writes to the main repository's
shared `.git` directory so commands such as `git commit` can update refs and
the index", with "writes to `hooks/` and `config` inside that directory"
denied. So a worktree lane's write set reaches outside the worktree by design,
and the deny inside it is what keeps that from being an execution sink.

Second, the changelog: 2.1.314 (2026-10-30) fixed "sandbox protections not
applying to a worktree entered by `claude -p --resume` or `--continue`". That
is the Agent OS lane exactly — non-interactive, resumed, in an isolated
worktree — so before 2026-10-30 a resumed lane that believed it was sandboxed
was not. The tier answer this brief asks for therefore has to include a
minimum engine version and a runtime check that the sandbox is on, because the
page's own warning applies: "don't take a clean start as proof your settings
loaded."

Three more rows gain evidence. `sandbox.excludedCommands` was described
wrongly until 2.1.314: not "listed commands always run outside the sandbox"
but "every command in a call must match an entry", so a compound command with
one unlisted part stays sandboxed, and a pattern beginning `unshare` stays
sandboxed regardless. Protected-path group one now also names
`.claude/workflows` and `.claude/scheduled_tasks.json`. And the file tools,
which run on the host outside the sandbox, finally have an all-modes write
deny: `permissions.blockWritesOutsideWorkingDirectories` makes "Write, Edit
and NotebookEdit refuse paths outside the working directories in every
permission mode" (2.1.314, changelog only — not yet on the settings
reference). Its documented sibling for reads covers `Read`, `Grep`, `Glob` and
`LSP` "in every permission mode, including `bypassPermissions`". One leak
closed alongside them: `--restricted` sessions could upload "files from
outside the working directories when a Read allow rule covered them"
(2.1.316).

### Two critical records show the pattern in its purest form

CVE-2026-50548 and CVE-2026-50549, both published 2026-06-25, both CVSS v4.0
9.3 critical, both Cursor before 3.0, read from the CVE Project's raw JSON on
2026-11-02. In the first, the sandbox "grants write access to the command's
working directory" and the agent could modify the `working_directory`
parameter so the sandbox "include[d] writable paths outside the intended
workspace" (CWE-22). In the second, the agent canonicalizes a write target to
confirm it stays inside the workspace, "but when canonicalization fails it
falls back to the original path and writes without approval", which an
in-workspace symlink to a non-existent or unreadable target forces (CWE-59).
Both records name the same payoff, "overwriting the cursorsandbox helper so
later commands run unsandboxed", "with no user interaction beyond a benign
prompt".

These are the highest-rated agent sandbox escapes this corpus holds, and
neither attacked an isolation primitive. One trusted a parameter the agent
chose; the other fell back to an unverified value when its check failed. Add
both to the checklist as the stated form of the failure: a containment
decision must name the path the write lands on, and a check that cannot
complete must deny.

## Queued 2026-11-05

The side-channel checklist is queued as Idea `01M6MXXW9R197S4RVMN7TFVV7W`:
one row per side channel and one column per containment tier in
`docs/SECURITY_THREAT_MODEL.md`, with resolving test references or a plain
"untested". It changes no code. Descriptor pinning stays unqueued here.
