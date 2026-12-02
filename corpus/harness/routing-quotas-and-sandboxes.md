---
title: Routing, subscription quotas, and sandboxes — September 2026 facts
source: arXiv, vLLM, LiteLLM, vendor help centers; Claude Code, platform, and help-centre pages read 2026-11-02
fetched: 2026-11-02
reverify: 45
topics: routing, LLM router, quotas, rate limits, sandboxes, Firecracker, gVisor, cost
kind: research
corpus_status: current
applies: planning, execution
paths: agentos/routing.py, agentos/engine_quota.py, agentos/engine_health.py, agentos/runner/remote.py
---

# Routing, quotas, and sandboxes

## Routing: static classifiers plateau

- LLMRouterBench (arXiv:2601.07206; 400K instances, 33 models): many
  routing methods including commercial routers do not reliably beat a simple
  baseline; the oracle gap is driven by model-recall failures; larger
  ensembles show diminishing returns versus curation.
- The Routing Plateau (arXiv:2606.07587, 2026-05-27): routers learn global
  averages, not query-specific signals (21 methods, 5 benchmarks).
- Agent-as-a-Router (arXiv:2606.22902, 2026-06-26): execution-grounded
  feedback and memory. Per-dimension performance statistics alone gave 15.3%
  relative gain; the full loop had lowest cumulative regret and generalized
  out of distribution where a static BERT router overfit.
- Session-aware routing (vLLM blog 2026-06-02): hard locks during tool
  loops, reset boundaries, switch economics; 79.29% fewer switches, zero
  unsafe, over 21,600 turns.
- Co-failure: 3- and 5-version code ensembles realize 0.43 and 0.44 of the
  independence-expected gain; same-model below 0.3 (arXiv:2607.02808,
  2026-07-02; Grok discovery).
- LiteLLM complexity router: 27% cheaper on a 21-task Terminal-Bench subset
  at equal solves; 47 to 68% list-price savings on one deployment (LiteLLM
  blog 2026-08-08 and 2026-08-10; n=21, one trial; Grok discovery).
- Three tiers, pricing re-verified unchanged on the platform pricing page,
  read 2026-11-02: Opus 5.5 $4/$20 per MTok ($8/$40 fast mode, cache read
  $0.20), Sonnet 5.5 $2/$10 with cache reads at $0.10, Haiku 5.5 $0.10/$0.50
  for prompts up to 100,000 tokens and $0.50/$2.50 over it. Fable 5.1 at
  $10/$50 leads the table; Mythos 5.1, at the same prices, moved down to
  "Additional models".
  https://platform.claude.com/docs/en/about-claude/pricing
- The cache-hit multiplier is no longer one number. Cache hits and refreshes
  are 0.025x base input on Fable 5.1 and Mythos 5.1, 0.05x on Opus 5.5 and
  Sonnet 5.5, and "the standard 0.1x multiplier" elsewhere (re-verified
  2026-11-02, wording unchanged). A cost model that assumes 10% of input for a
  cache read is wrong by 2x on the current top tiers.
- Fast mode is being withdrawn from one model. The changelog states fast mode
  for Opus 4.8 is "deprecated ... as of October 30, 2026", will be removed on
  November 30, 2026, and that after removal "fast mode requests on Opus 4.8
  return an error and do not fall back to standard Opus 4.8" (2.1.316,
  2026-10-31). The platform pricing page, read 2026-11-02, still lists Opus 5
  and Opus 4.8 fast mode at $10/$50 as a research preview with no deprecation
  note, so the two primary pages disagree on freshness. A lane that names fast
  mode must name the model it is pinned to and must not assume a fallback.
- Haiku 5.5 is the one current model excluded from the full 1M context window
  at standard pricing; Claude 4.6 and later otherwise carry it, with "a
  900k-token request billed at the same per-token rate as a 9k-token
  request".
- Effort is a routing rung with published curves. The launch pages plot
  score against cost per task at Low, Med, High, Xhigh, and Max; the vendor
  claims Sonnet 5.5 at Low or Medium beats Sonnet 5's best score for about a
  tenth of the cost per task. Claude Code defaults to Medium, the Claude
  Platform to High. Higher is not always better: see the FrontierCode case
  in the verification file.
- Prompt length is now a price boundary. On Haiku 5.5 a request whose prompt
  passes 100,000 tokens pays five times the lower prices, each request is
  priced on its own, and cache reads count toward the threshold. US-only
  `inference_geo` adds 1.1x on every category. A lane that lets a
  conversation grow past the boundary changes its own unit cost, which ties
  the routing choice to the compaction policy.

Correction path: record per-dimension outcomes in the routing ledger,
including effort level and prompt-length band. Do not build a prompt-only
classifier. Keep the rate card on the current generation: on 2026-10-12
`agentos/rate_card.json` stopped at Sonnet 5 and Opus 5 with no Haiku row.
Trajectory and co-failure experiments are future ideas 12 and 13.

## Subscription quotas (drives engine_quota)

- Claude Code, help centre read 2026-10-12 (reachable this week): a
  five-hour session limit and a weekly limit, a separate weekly Fable limit
  on Max, one pool shared across claude.ai, Claude Code, Desktop, and the
  IDE extensions, and per-member limits on Team. Usage depends on the
  conversation, the features used, the model, "and the effort level you've
  selected", so effort meters quota as well as cost. With usage credits on,
  hitting a limit switches to pay-as-you-go at standard API rates until the
  monthly spend limit or the balance runs out. A monthly API credit for Max
  and Team subscribers was announced 2026-10-07. No numeric weekly figure
  appears on these pages, so the 2026-09-14 rise of 25% and the end of the
  50% boost stay announced figures only.
  https://support.claude.com/en/articles/11647753-how-do-usage-and-length-limits-work
- Re-read 2026-11-02, still with no numeric weekly figure, a third week.
  Two statements are sharper than the earlier reading. The weekly reset is a
  fixed per-account clock: "Weekly limits reset at a fixed time each week that
  is assigned to your account", and "your reset day and time stay the same
  regardless of when you start using Claude or when your subscription
  begins", visible under Settings > Usage. And "verified Ultra accounts don't
  have a five-hour limit". So the weekly boundary is predictable per account
  and discoverable, unlike the Codex anchor below, and `engine_quota` can hold
  a fixed reset time rather than infer a rolling window. Earlier levers stand:
  `/usage` warns on max effort, workflows, always-on context and large tool
  results (2.1.299), and Pro and Max sessions warn before resuming an inactive
  conversation that "would use a noticeable share of your 5-hour usage limit"
  (2.1.304).
- Effort is now settable and capped from outside the session.
  `CLAUDE_CODE_SUBAGENT_EFFORT` sets the effort subagents run at "when nothing
  else names one, instead of inheriting the session's" (2.1.316, 2026-10-31),
  and an organization's admin can cap a model's effort: sessions used to fail
  "turn after turn with 'Invalid effort level'", and the engine now "lowers the
  effort, retries, and says which level it uses" (2.1.314, 2026-10-30). An
  effort-keyed cost model must therefore read the effort in force, not the one
  the lane asked for. One unattended-lane defect in the same release: "Continue
  automatically at usage limit" could continue "more than three times without a
  prompt from you when a task restarted itself between waits (a /goal
  check-in, a background or scheduled task)".
- Codex: 5-hour window plus unpublished weekly cap; ad hoc goodwill resets;
  weekly anchor observed moving (openai/codex issue #42660, 2026-09-04; Grok
  discovery).
- Gemini CLI retired 2026-06-18 in favor of Antigravity (community reports;
  Google quotas page still lists shared daily request quotas).
- Kimi Code: 7-day credits, 5-hour window, and a monthly membership pool
  that freezes Code when exhausted; Extra Usage bypasses caps (Kimi help).
- Grok Build: one weekly pool shared across Grok products; tokens
  unpublished.
- Heavy users run several subscriptions plus a gateway and switch when a
  meter dies; `cclimits` checks all meters locally (GitHub, 2026-09-03).
- `allowedProviders` (2.1.285, 2026-09-29) limits which API providers a
  machine may use, and `CLAUDE_CODE_WORKFLOW_SUBAGENT_MODEL` (2.1.296,
  2026-10-09) pins every workflow agent to one model while other subagents
  keep theirs.

## Sandboxes: primitives and where they failed

| Provider | Primitive | Note |
|---|---|---|
| E2B, Vercel Sandbox, Fly | Firecracker microVM | E2B about $0.109/h at 2 vCPU + 0.5 GiB; Fly Sprites keep FS warm |
| Modal | gVisor | GPU in sandbox; CPU premium over Functions |
| Daytona | containers, optional Kata/Sysbox | about 90 ms cold start (vendor) |
| Cloudflare Sandbox SDK | Containers + Durable Objects | 1.0 preview 2026-08-07 |
| Claude Code local | macOS Seatbelt, Linux bubblewrap | Bash, PowerShell, Monitor commands only; file tools, MCP servers, hooks run on the host |
| Claude Code sandbox runtime | same primitives, whole process | open-source `@anthropic-ai/sandbox-runtime`; no "beta research preview" label on the sandboxing page on 2026-10-26 or 2026-11-02 |
| Docker Sandboxes | microVM with its own daemon | standalone, no Docker Desktop |
| Anthropic cloud sessions | managed VM | proxy allowlist; a second proxy holds the git token outside the sandbox |

Claude Code sandbox docs, read 2026-10-05.

Both Anthropic Managed Agents and OpenAI's Agents API (2026-09-10) treat
the sandbox as pluggable and decoupled from the harness. Managed Agents
cloud sandboxes are "isolated Linux containers on Anthropic-managed
infrastructure" with a fixed language and database image and `docker` at
"limited availability"; self-hosted sandboxes run on the operator's own
workers (beta, read 2026-10-12).

A session budget there is a hard ceiling on list cost: the platform prices
what the session consumes at public list rates and stops issuing new model
requests at the cap, the in-flight request still finishes so the final cost
lands a fraction past it, and the session goes idle rather than terminating,
resuming if the budget is raised or removed. Deployments apply the same
budget per session. Read 2026-10-26, the overshoot is now bounded and the
cap is exact: enforcement is "between model requests, not mid-request",
"every thread pauses before its next request", "model spend past the cap is
at most the cost of one model request for each thread", the tool calls in
that last response still run and still count, and the cap is a whole number
of US cents written as a string, with decimal forms rejected. List cost is
not the operator's contracted price.
https://platform.claude.com/docs/en/managed-agents/budgets

Session runtime is the second billed dimension and it is cheap: $0.08 per
session-hour, metered to the millisecond and only while the session's status
is `running`, with `idle`, `rescheduling`, and `terminated` time excluded; it
replaces container-hour billing (pricing page, read 2026-10-26). Against the
table above, a platform agent-session hour costs less than the Firecracker
microVM hour Agent OS rents, and an idle mission costs nothing there. The
comparison Agent OS has to win is authority and proof, not sandbox price.

Where isolation failed in 2026 was the side channel, not the primitive. See
the governance file.

## The vendor's own documented limits

From the Claude Code sandboxing and sandbox-environment pages, re-read
2026-11-02. Each is a stated limit, not a finding.

Start from the defaults, which are permissive. The sandbox is off by
default. With it on, a sandboxed command may read most of the machine,
credential files such as `~/.ssh` and `~/.aws/credentials` included, and
inherits Claude Code's environment variables, secrets included. The levers
are `filesystem.denyRead`, the `credentials` block, and
`CLAUDE_CODE_SUBPROCESS_ENV_SCRUB`. There is no built-in credential deny
list, so only what you list is restricted.

- The built-in proxy allows by the client-supplied hostname and does not
  inspect TLS, so code inside the sandbox can use domain fronting to reach
  hosts off the allowlist; a broad entry such as `github.com` "can create
  paths for data exfiltration." The new experimental `network.tlsTerminate`
  terminates TLS for credential masking only and "does not add content
  filtering"; TLS-aware isolation is "an active area of development."
- `allowUnixSockets` on `/var/run/docker.sock` "effectively grants access to
  the host system." Writable directories holding `$PATH` executables or
  shell startup files escalate the same way.
- `enableWeakerNestedSandbox`, needed to run inside Docker without
  privileged namespaces, "considerably weakens security."
- `allowAppleEvents` "removes code-execution isolation": sandboxed commands
  can launch other applications unsandboxed with no prompt.
- The sandbox denies writes to the paths the harness loads configuration and
  code from, because a command that could edit them "could grant itself
  permissions, or add a hook or MCP server that Claude Code runs outside the
  sandbox". Four groups, anchored on the working directory and the
  directories above it, so a repository a mission clones into a subdirectory
  mid-run is still not covered by the list as written. A symlink that appears
  at a protected settings file's path is followed from the next command. No
  `allowWrite` entry or `Edit` allow rule lifts the protection.
- Without a valid settings file the runtime starts anyway with network
  blocked: "Don't take a clean start as proof your settings loaded."
- New on 2026-10-26, and the sharpest of these:
  `sandbox.allowNestedUserNamespaces` (2.1.305, 2026-10-20) lets sandboxed
  commands create user namespaces on
  Linux and WSL2, which Chromium and rootless podman need. The page states
  that setting it "you turn off a security boundary: code from a sandboxed
  command can end up running outside the sandbox", that protected paths and
  `credentials.files` then stop being load-bearing, and that "in auto-allow
  mode, that command can run without a permission prompt". It is user or
  managed scope only, so a repository cannot turn it on.
- On Ubuntu 24.04 and later "the default AppArmor policy prevents bubblewrap
  from creating the user namespaces it needs for isolation", so the sandbox
  does not start until an operator installs an AppArmor profile for `bwrap`;
  the profile "applies only to `bwrap` itself, not to the commands it runs".
  This is a host-provisioning fact for the persistent Linux core, not a
  configuration one. 2.1.310 (2026-10-23) made `/sandbox` name it.
- The protected-path groups moved, and the git-config execution sink is now
  inside them: group two, "in your working directory only", names "shell
  startup files such as `.bashrc` and `.zshrc`, `.gitconfig`, the `.vscode`
  and `.idea` directories, and `hooks` and `config` inside `.git`". Group
  three is stated more precisely and with a hole: a `config` file is denied
  even with no `HEAD`; "on Linux and WSL2, a sandboxed command can create"
  a top-level `HEAD`, `objects`, or `refs` where none exists; and a newer
  such entry is deleted only "after a sandboxed command ends" and "unless
  it's a folder with contents", a populated `objects` or `refs` surviving
  unless a `HEAD` was present when the sandbox last built its configuration.
- Commands the settings exclude from the sandbox now "ask before writing to
  its write-list paths while the sandbox is enabled but cannot run", and the
  unsandboxed fallback is refused there (2.1.309, 2026-10-22). The
  `excludedCommands` description was wrong until 2.1.314 (2026-10-30): it said
  listed commands always run outside the sandbox, and "it now says every
  command in a call must match an entry". A compound command with one
  unlisted part stays sandboxed. A pattern that begins with `unshare` stays
  sandboxed whatever is listed, "because `unshare` can start any other
  program".
- **A worktree widens the write set, and once had none.** New on the page
  (read 2026-11-02): "when the working directory is a linked git worktree,
  the sandbox also allows writes to the main repository's shared `.git`
  directory so commands such as `git commit` can update refs and the index",
  with "writes to `hooks/` and `config` inside that directory" still denied.
  Worse, until 2.1.314 (2026-10-30) sandbox protections did not apply at all
  "to a worktree entered by `claude -p --resume` or `--continue`". That is the
  exact shape of an Agent OS lane: non-interactive, resumed, in an isolated
  worktree. Any tier that claims the sandbox must assert the engine version
  and check the sandbox is on, because the page's own warning applies --
  "don't take a clean start as proof your settings loaded".
- Protected-path group one now also names the files the engine runs on its
  own, `.claude/workflows` and `.claude/scheduled_tasks.json`, alongside the
  settings files and the `skills`, `agents`, `commands` and `hooks`
  directories (read 2026-11-02).
- A new all-modes write block arrived in the changelog only, not yet on the
  settings reference (read 2026-11-02):
  `permissions.blockWritesOutsideWorkingDirectories` makes "Write, Edit and
  NotebookEdit refuse paths outside the working directories in every
  permission mode" (2.1.314, 2026-10-30). Its documented sibling
  `blockReadsOutsideWorkingDirectories` refuses reads "in every permission
  mode, including `bypassPermissions`", keeping the engine's own skills,
  plugins, rules and `CLAUDE.md` readable. These are the first denies that
  cover the file tools, which run on the host outside the sandbox, so a
  containment tier can now bound the file tools and not only Bash. One leak
  closed with them: `--restricted` sessions could upload "files from outside
  the working directories when a Read allow rule covered them" (2.1.316).
- Still outside the sandbox with full access, by the page's own list: plugin
  monitors and LSP servers, alongside the file tools, MCP servers, and hooks
  recorded above.
- The page read 2026-10-26 no longer carries the "beta research preview"
  label for the standalone `@anthropic-ai/sandbox-runtime`; its only maturity
  label is "experimental", on `network.tlsTerminate`. The page was
  restructured in the same period, so the label's removal is not attributed
  to a release.

Correction path: for any tier Agent OS runs, record which of these the tier
leaves open, and assert the deny list covers repositories created during a
run, not only the ones present at launch. A mission that clones a repository
reads that repository's settings file as an authority input, so the tier
must state which scope wins before the clone happens.

## Cost

Published inference cost per SWE task ranges from about $0.05 to more than
$20 by model and harness; sandbox CPU is cents per hour. Remote versus Mac is
a token-policy and quota question, not a VM-price question. Since 2.1.278
(2026-09-19) auto mode on the Claude API, Enterprise, Bedrock, Vertex,
Foundry, and gateways uses a server-side classifier that does not charge for
its overhead. Token counts are not comparable across model generations:
Haiku 5.5 ships an updated tokenizer and "uses slightly more tokens per
task" than Haiku 4.5 (launch page, read 2026-10-12).

## Invalidation

Re-verify whenever a vendor publishes weekly token numbers, when a model
tier changes price, and if a cache-hit multiplier changes again. No model
other than Haiku 5.5 priced by prompt length on 2026-10-26, so that boundary
is still a single-model mechanism. The sandbox runtime's "beta research
preview" label was gone from the sandboxing page on 2026-10-26; confirm
against the package's own page when one is reachable. The Opus 4.8 fast-mode removal is due 2026-11-30 and should be
confirmed on the pricing page then. Codex, Gemini, Kimi, Grok, and the
sandbox-provider rows were not re-verified on 2026-10-26 or 2026-11-02:
openai.com, help.openai.com, cursor.com, e2b.dev, fly.io, modal.com, and the
Cloudflare developer hosts are all unreachable from the refresh container.
