---
source: local CLI --help output (vendored verbatim)
fetched: 2026-11-04
reverify: 14
binary: /Users/owner/.local/bin/muse
binary_source: recorded
version: Muse Code 1.4.14 (1.4.14-R7309.1)
---

# muse CLI — vendored help (authoritative for flag shapes)

Vendored because assumed CLI contracts are the top failure cluster (resume-argv incident 2026-07-30). Regenerate with `python3 tools/vendor_cli_docs.py` after any CLI update.

## `/Users/owner/.local/bin/muse --help`

```
muse — interactive terminal coding agent

If no subcommand is given, options run the interactive TUI; pass a prompt to start
a session, or use a command below.

Usage: muse [OPTIONS] [PROMPT]
       muse [OPTIONS] <COMMAND>

Commands:
  resume           Resume a previous session (--last or <session-ref>)
  exec             Run one prompt non-interactively (headless)
  config           Validate enterprise configuration documents
  export           Export a session transcript to a file
  trace            Inspect a recorded session or run trace
  model-profile    Show what a model resolves to per knob and effort tier
  skills           List, inspect, enable, or disable skills
  voice            Transcribe an audio clip into text
  plugins          Validate and manage plugin bundles
  sandbox          Check or set up the OS sandbox
  schema           Export the MSP wire schema (JSON Schema or TypeScript)
  serve            Serve an MSP session host over stdio
  session-message  List or send cross-session messages
  mcp              Log in to or out of an MCP server (OAuth)
  auth             Store provider API credentials
  login            Log in to a provider
  logout           Remove stored provider credentials
  usage            Show your subscription allowance
  init             Scaffold agent config in this workspace

Options:
  -h, --help
          Print help
  -V, --version
          Print version
      --agents <JSON>
          Supply one ephemeral agent-definition overlay
      --provider <MODE>
          Startup provider: echo, meta, or local (default: meta)
      --preset <NAME>
          Run a built-in preset: native-basic, miniswe, empty, ac_orch,
          openai-apply-patch
      --model <MODEL>
          Model id for non-echo providers
      --contributor-mode <on|off>
          Per-run contributor mode override (this run only; never persisted)
  -c, --config <KEY=VALUE>
          Set one setting for this run (repeatable; values are JSON). Secrets
          only as whole-value ${VAR}; unknown or clashing keys refuse the run.
      --reasoning-effort <EFFORT>
          Meta reasoning effort: none|minimal|low|medium|high|xhigh|max|ultra
          (default: high; alias: --effort)
      --base-url <URL>
          Override the Meta provider base URL
      --image <PATH>
          Attach a local image file to the next submitted prompt
      --workspace <PATH>
          Register policy-gated workspace tools rooted at PATH
  -w, --worktree [<MODE>]
          Session Git worktree: off|create|existing; a bare -w means create
          (default: off)
      --worktree-base <REF>
          Base ref for --worktree create (default: HEAD)
      --worktree-existing <PATH>
          Existing worktree path for --worktree existing
      --parallel-tool-calls
          Enable Meta API parallel tool calls
      --no-parallel-tool-calls
          Disable Meta API parallel tool calls
      --subagent-worktree-isolation
          Compatibility flag; capability defaults on. Only an affirmative
          per-child request asks for isolation; omission stays shared. Requests
          may reject when capability, provider, or Git prerequisites are
          unavailable.
      --approval-mode <MODE>
          Tool approval mode: untrusted|on-request|never (default: on-request)
      --permission-profile <ID>
          Select a named permission profile for this session.
      --approval-judge <off|on>
          LLM approval judge for Prompt-bound calls (default: on)
      --no-session-log
          Do not persist session event logs to disk
      --echo-delay-ms <MS>
          Deterministic echo reply delay (echo provider only)

Safety (approval and the sandbox are ON by default):
      --yolo
          Disable approval and sandbox, trust this workspace, enable async
          questions (this run)
      --disable-request-user-input
          Withhold request_user_input for this run
      --trust-workspace
          Trust this workspace for this run (load its skills and rules); does
          not save trust
      --disable-approval
          Disable tool approval prompts for this workspace run
      --disable-sandbox
          Disable shell filesystem/network sandboxing for this run
      --sandbox-network <MODE>
          Sandbox network mode: restricted|enabled|proxy-only (default:
          proxy-only)
      --disable-write
          Disable non-shell workspace filesystem writes
      --disable-shell
          Disable workspace shell execution
      --enable-shell-tool
          Use the legacy shell tool instead of the managed platform shell

Run `muse <command> --help` for command-specific options.
```

## `/Users/owner/.local/bin/muse exec --help`

```
muse exec — run one prompt non-interactively (headless)

Usage: muse exec [OPTIONS] [PROMPT]

Options:
      --json
          Emit machine-readable JSONL events on stdout
      --prompt-file <PATH>
          Read the prompt from a file instead of an argument
      --api-key-stdin
          Read the provider API key from stdin
      --provider <MODE>
          Startup provider: echo or meta (default: meta)
      --preset <NAME>
          Run a built-in preset: native-basic, miniswe, empty, ac_orch,
          openai-apply-patch
      --permission-profile <ID>
          Select a named permission profile for this session.
      --model <ID>
          Model id for non-echo providers
      --contributor-mode <on|off>
          Per-run contributor mode override (this run only; never persisted)
  -c, --config <KEY=VALUE>
          Set one setting for this run (repeatable; values are JSON). Secrets
          only as whole-value ${VAR}; unknown or clashing keys refuse the run.
      --reasoning-effort <EFFORT>
          Meta reasoning effort: none|minimal|low|medium|high|xhigh|max|ultra
          (default: high; alias: --effort)
      --parallel-tool-calls
          Enable Meta API parallel tool calls
      --no-parallel-tool-calls
          Disable Meta API parallel tool calls
      --base-url <URL>
          Override the provider base URL
      --image <PATH>
          Attach a local image file (repeatable)
      --workspace <PATH>
          Root policy-gated workspace tools at PATH
  -w, --worktree [<MODE>]
          Session git worktree: off|create|existing
      --worktree-base <REF>
          Base ref for --worktree create (default: HEAD)
      --worktree-existing <PATH>
          Existing worktree path for --worktree existing
      --context-compaction-strategy <ID>
          Context compaction strategy: summary-preserved-suffix/v1,
          prefix-extension-summary/v1, prefix-extension-inventory-summary/v1
      --context-compaction-soft-threshold <FRAC>
          Soft compaction threshold
      --context-compaction-hard-threshold <FRAC>
          Hard compaction threshold
      --output-schema <FILE>
          Shape the final answer with the JSON schema in FILE (meta provider
          only)
      --max-model-steps <N>
          Cap the number of model steps
      --max-tool-output-bytes <N>
          Cap tool output bytes fed back to the model (0 or >=9)
      --session-id <UUID>
          Use a specific session id
      --allow-workspace-switch
          Allow switching the workspace mid-run
      --user-input-auto-resolve
          Offer request_user_input and auto-cancel prompts (headless)
      --subagent-worktree-isolation
          Compatibility flag; capability defaults on. Only an affirmative
          per-child request asks for isolation; omission stays shared. Requests
          may reject when capability, provider, or Git prerequisites are
          unavailable.
      --disable-web-tools
          Disable web tools for this run
      --disable-reminders
          Disable reminder agents for this run
      --disable-request-user-input
          Withhold request_user_input for this run
      --no-foreign-personal-context
          Exclude foreign personal rules and skills from this run
      --no-session-log
          Do not persist session event logs to disk
      --approval-mode <MODE>
          Tool approval mode: untrusted|on-request|never (default: on-request)
      --approval-judge <off|on>
          LLM approval judge for Prompt-bound calls (default: on)
  -h, --help
          Print this help

Safety (approval and the sandbox are ON by default):
      --yolo
          Disable approval and sandbox, trust this workspace (this run)
      --trust-workspace
          Load this workspace's skills and rules (this run)
      --disable-approval
          Disable tool approval prompts for this run
      --disable-sandbox
          Disable shell filesystem/network sandboxing for this run
      --sandbox-network <MODE>
          Sandbox network mode (default: proxy-only)
      --disable-write
          Disable non-shell workspace filesystem writes
      --disable-shell
          Disable workspace shell execution
      --enable-shell-tool
          Use the legacy shell tool instead of the managed platform shell
```
