---
name: muse-code
description: How to drive the Muse Code engine correctly in Agent OS — headless muse exec runs, offline canaries, hermetic engine homes, and tier/pricing decisions. Use when driving or debugging the muse engine, running headless muse exec jobs, setting up muse canaries, or deciding between muse-spark-1.2 standard and contributor tiers.
---

# Muse Code — headless, hermetic, tier-aware

Verified facts below are for **Muse Code 0.1.0, verified 2026-08-06**. Pricing
lives in `docs/COST_MODEL.md`; this skill is the operating recipe.

## Headless recipe

```
muse exec --json --no-session-log --disable-approval --disable-sandbox \
  --model muse-wonder-contributor --prompt-file <f>
```

Why each flag:

- `--json` — JSONL event stream on stdout; the only parseable headless output.
- `--no-session-log` — session logs write outside the worktree; disable them
  so the run stays inside the harness's writable bounds.
- `--disable-approval` — approval prompts hang headless runs forever (nobody
  is there to answer).
- `--disable-sandbox` — Muse's inner Seatbelt sandbox conflicts with the
  harness's outer containment; nested sandboxing fails.
- `--model muse-wonder-contributor` — the Agent OS pipeline default under
  the 2026-10-12 owner ruling (see Tier rule below). While the Meta account
  lacks Wonder access the run fails with "model `muse-wonder` does not exist
  or you lack access" (exit 1); `muse-spark-1.3-contributor` is the explicit
  fallback (`MUSE_FALLBACK_MODEL`), never applied automatically.
- `--prompt-file <f>` — the harness owns prompt files; never inline a prompt
  on argv.

**Never `--yolo` in the pipeline.** It trusts the workspace and loads repo
`AGENTS.md`/skills, which defeats containment and prompt control.

## Exit codes

- `0` — completed (exit 0 is **not** correctness; the model may have done the
  wrong thing — judge the diff, not the code).
- `1` — failed or cancelled.
- `2` — usage error (bad flags/args).
- `130` / `143` — signals (SIGINT / SIGTERM).

## JSONL stream shape

- Final message: the last `run.terminal.*` event, `payload.text`.
- Errors: `task.lifecycle.failed` events, `payload.event.reason`.

## Offline canary

```
muse exec --provider echo --json --no-session-log ping
```

The `echo` provider needs no auth and no network — use it as the engine
canary that proves the binary spawns and streams without burning tokens.

## Auth

- Browser-login session lives at `~/.config/muse/auth.json` — a plain `0600`
  file, no keychain.
- `META_API_KEY` env var overrides the session file.
- `muse logout` clears the session.

## Hermetic engine home

Set `XDG_CONFIG_HOME` to a dedicated dir containing
`muse/settings.json` with `schema_version: 1`. Otherwise muse loads the
owner's personal `~/.claude` skills (60+ observed on this machine) and runs
memory/skill/goal observer agents that make extra, unmetered-looking model
calls. Pipeline runs must be hermetic.

## Tier rule

| Tier | Input $/Mtok | Cached in $/Mtok | Output $/Mtok | Data use |
|---|---|---|---|---|
| muse-wonder-contributor | 4.00 ceiling | 0.20 ceiling | 20.00 ceiling | Pipeline default (owner ruling 2026-10-12); contributor rate unverified, published Wonder API rate is the ceiling |
| muse-spark-1.3-contributor | 0.10 assumed | 0.002 assumed | 0.20 assumed | Explicit fallback while Wonder access is missing |
| muse-spark-1.2 (standard) | 1.25 | 0.15 | 4.25 | Privacy-preserving; explicit override only |
| muse-spark-1.2-contributor | 0.10 | 0.002 | 0.20 | Former pipeline default; Meta may use prompts AND outputs for product improvement |

The 2026-10-12 owner ruling makes `muse-wonder-contributor` the Agent OS Muse
model and puts Muse in the engine rotation. The 2026-08-28 ruling approving
the contributor tier still stands: Meta may use pipeline prompts and outputs
for product improvement; an explicit per-run model override still selects
another tier unchanged. `muse model-profile show <id>` accepts any id and is
not a catalog check; only a live `muse exec` proves access.

## Docs

- Official docs fetch as raw markdown at `dev.meta.ai/docs/muse-code*.md`.
- Interesting built-in skills exist interactively: `/plan`, `/grilling`,
  `/taste`.
