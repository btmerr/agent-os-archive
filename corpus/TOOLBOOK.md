---
title: The designer toolbook — working recipes for every design tool in the shop
source: operational experience, 2026-07-18 → 2026-07-21 (iOS build + iPad research program); local re-check 2026-11-04
fetched: 2026-11-04
topics: toolbook, design-mode, grok, kimi, muse, gpt-image-2, figma, comps, proof-rig
---

# The designer toolbook

Working recipes + fresh caveats for every tool design work touches. This file
is design mode's tool layer: when design missions run, THIS is what the agents
load. Every entry was verified in anger; dates mark when.

## Re-checked 2026-11-04

A local re-check on Brian's Mac. It covers what can be checked without a
paid run. Older dates below mark the original proof.

- grok: Agent OS runs the pinned binary
  `~/.grok/downloads/grok-macos-aarch64` (0.2.93, through
  `AGENTOS_GROK_BIN`). `~/.grok/bin/grok` is now 1.0.46 alpha. The recipe's
  flags appear in `corpus/clis/grok.md`. The cancel caveat was not re-tested.
- kimi: the binary is present. `-p` and `--output-format` appear in
  `corpus/clis/kimi.md`.
- codex: now 0.160.1. `exec --ephemeral --skip-git-repo-check` appear in
  `corpus/clis/codex.md`. The image path was not re-run.
- Figma MCP: OAuth is still not granted. A 2026-11-04 session reported that
  the server needs authentication.
- Muse Code: now 1.4.14. Every flag in the headless recipe appears in
  `muse exec --help`. The offline echo canary exits 0 and ends with a
  `run.terminal.completed` event. The model ids were not re-checked.
- Repo tooling: every `tools/*.py` named below exists.
- Not re-checked: the Artifact and SendUserFile behaviour, the gpt-image-2
  limits, and the simulator proof rig.

Brand and visual design work is outside Agent OS by the owner's 2026-10-31
ruling. The design-tool sections stay as reference, not as a live program.

## Research tools

### grok (X + web live search) — verified 2026-07-21
- Binary: `~/.grok/bin/grok` — run `grok --version`; auto-update is on.
- **CRITICAL CAVEAT (version-independent — re-verify each design mission):**
  current builds (≥0.2.103) session-cancel headless runs that engage the
  agentic layer (skill loading, task spawning, file writes). Naive research
  prompts DIE with `stopReason: "Cancelled"` after burning input tokens.
- **The working incantation:** prepend to every prompt:
  "IMPORTANT EXECUTION CONSTRAINT: answer in a SINGLE response using ONLY your
  built-in live X/web search. Do NOT load any skills, do NOT write any files,
  do NOT spawn tasks or parallel agents." Then:
  `grok --output-format streaming-json --permission-mode auto --max-turns 30
  --cwd /tmp --prompt-file q.txt </dev/null > r.jsonl 2>&1 &`
- Completion: last line has `"type":"end"` with `stopReason: "EndTurn"`
  (Cancelled = dead run). Extract: concat `"type":"text"` events' `data`;
  strip narration before the first `#`. 2-4 parallel sweeps, one topic each.
- Full pattern: `~/.claude/skills/grok-x-research/SKILL.md` (user scope —
  outside the corpus index). ~$0.05-0.15/sweep.

### kimi (design consult / second opinion) — verified 2026-07-21
- Binary: `~/.kimi-code/bin/kimi`.
- Headless: `kimi -p "$(cat prompt.txt)" --output-format text > out.md`.
  Runs 1-3 min. Structured, opinionated prompts get structured, opinionated
  answers (the 2026-07-21 iPad consult produced exact pane geometries).
- Good for: design critique, layout architecture, "is X a gimmick" calls.
  Treat as a consulting designer: valuable input, never authority.

### gpt-image-2 (generated reference boards) — WORKING via codex, verified 2026-07-21
- Policy (build-product-ui): divergence layer only, never the spec.
- **The key-free path (rides codex's ChatGPT auth — no OPENAI_API_KEY):**
  `codex exec --ephemeral --skip-git-repo-check '$imagegen <prompt>. Save the
  final PNG at /abs/path.png.'` — raw outputs land under
  `$CODEX_HOME/generated_images/<run-id>/`; codex copies to the requested
  destination. No direct size/quality args on this path.
- **The script path (size/quality control; needs a platform key):**
  `uv run --no-project --with openai python
  ~/.codex/skills/.system/imagegen/scripts/image_gen.py generate
  --prompt "…" --size 1536x1024 --quality medium --out /abs/out.png`
- Constraints (gpt-image-2): edges multiples of 16, ≤3840px, aspect ≤3:1,
  total pixels 655,360–8,294,400 (smallest square 816×816); png/jpeg/webp;
  NO native transparency; existing output needs `--force`.
- Direct REST (`/v1/images/generations`) requires a platform API key —
  `~/.codex/auth.json`'s OPENAI_API_KEY field is EMPTY (ChatGPT login auth);
  use the codex paths above instead.
- Source: asked codex itself (2026-07-21) — "ask the tool's own agent" is a
  legitimate documentation move; it answered with exact invocations.

### Web-research agents (depth) + WebSearch (speed)
- Pattern: 1-3 background general-purpose agents with tightly-scoped
  deliverable contracts ("dense, cited, no fluff; (a)…(d) structure") for
  parallel depth; direct WebSearch for quick landscape checks. Grok covers
  timeliness/X signal; web agents verify against primary sources. The
  2026-07-21 iPad program: 2 agents + 3 grok sweeps + kimi ≈ full coverage
  in ~25 min wall-clock.

## Making + showing visuals

### The comp pipeline (raster/spec → working design) — verified 2026-07-21
1. Write the comp as a single-file HTML+CSS (tokens-first custom properties,
   both themes via `prefers-color-scheme` + `data-theme` overrides, real
   product content — never lorem).
2. Publish via the Artifact tool → shareable URL (private; viewer must be
   signed into claude.ai — a signed-out phone browser shows NOTHING, verified
   2026-07-21). Harness-version-dependent: re-check the tool exists and
   behaves this way in the current harness before relying on it.
3. **Phone-reliable fallback: SendUserFile with display:render** — renders
   inline in the conversation, no login context needed. Also
   harness-version-dependent.
4. For Figma: `generate_figma_design` captures the live page into EDITABLE
   frames (see Figma section).

### Figma MCP — installed 2026-07-21; OAuth still un-granted as of 2026-07-30
- `claude plugin install figma@claude-plugins-official` (done, user scope).
  Tools load at SESSION START — a session that installs it won't see them;
  the next session will, after a one-time Figma OAuth (Brian's click).
  That OAuth has still not been granted — the owner's click is a hard
  blocker for any Figma MCP use.
- Write access facts (Feb-Mar 2026): `use_figma` writes native frames/
  components/variables; `generate_figma_design` captures live browser UI into
  editable frames. Brian's Pro + Full seat unlocks; usage-priced beta.
  Code Connect + Variables REST are Enterprise-gated — do not attempt.
- Tranche-0 pipeline: HTML comp → capture → editable frames → `use_figma`
  pass for components/variables/Auto Layout. Capture ≠ full parity: the
  post-pass is where components/variables/constraints happen.

### Simulator proof rig (native app screenshots) — verified 2026-07-19
- Rig: dense-state disposable server (seed via test_service_loop stubs +
  `service._set_state`; no-op `service._poll_running` for synthetic RUNNING).
- DEBUG launch args: `-agentos.baseURL` `-agentos-token` `-agentos-tab <tab>`
  `-agentos-link agentos://decision/<id>`.
- **NEVER `simctl openurl`** for deep links — springboard "Open in?" dialog
  can't be tapped headlessly and a stuck dialog breaks later launch args;
  reboot the sim to clear.
- Downscale full-res sim shots with `sips -Z 1400` to a scratch copy before
  reading — an unconditional habit. Full mechanics: `apps/ios/README.md`.

## Design law (what governs the output)

- Product authority, in order:
  `docs/design/DESIGN_SYSTEM.md` →
  `docs/design/work-canvas-builds/reference-manifest.json` and its inspected
  reference images → the nine current Figma pages recorded for
  `FIGMA_FILE_KEY_1` → rendered runtime proof. The product model is
  Work / Builds / Library with Note / Canvas inside Work. `UX2_PROPOSAL.md`,
  Mission Atelier reset studies, old cockpit composition, and non-current
  Figma pages are historical only.
- For iPad Canvas work, add `corpus/design/ipad/SYNTHESIS.md`, the Apple
  rulebook, and best-apps teardown as platform doctrine; they may refine
  native composition but may not replace the product model or vocabulary.
- Research references: `corpus/research/2026-07-ios-world-class-design.md`
  (verified iOS-26 findings) · `2026-07-competitive-strategy.md` (the
  positioning decision record) · `corpus/design/ipad/*` (this program).
- Cross-surface: `ui-surface-parity` skill — consumer state/action meaning
  moves together, while the published visual rollout remains web → iPhone →
  iPad Canvas. Brian's device is the acceptance gate; claims stay
  "simulator-verified, device proof pending" until his screenshots exist.
- Sibling corpus precedent: jammy-cinema `docs/STACK/<tool>.md` + the
  docs-first rule (read the reference BEFORE building; if a capability isn't
  covered, research it and ADD it while building).

## Repo tooling (operating, not design)

- `python3 tools/fastlane.py ship|watch|deployed|gateblock` — the fast-lane
  operator loop: submit owner specs, watch missions, prove deployment, and
  diagnose gate blocks.
- `python3 tools/epoch.py archive|seed|verify|export` — graph epoch cuts:
  archive the old epoch, seed the new one, verify, and export.
- `python3 tools/slopcheck.py` — mechanical slop/deadness audit of the tree
  (optionally `--coverage-data` with the coverage dev tool installed).
- `python3 tools/mcpcall.py TOOL '<json>'` — one-shot MCP tool calls against
  the running server.
- `python3 tools/housekeeping.py` — safely reclaim terminal mission worktrees
  and completed remote branches.
- `python3 tools/test_gate.py` — the canonical sharded sub-60s release gate.
- `python3 tools/verify_work_browser.py` — the deployed-surface browser proof
  rig for UI missions.
- `python3 tools/corpus.py build|search|packet|shadow|eval|doctor` — the
  digest-current corpus index, bounded model-neutral packets, pre-injection
  evidence capture, fixed retrieval evaluation, and health report.
- Rule: a new `tools/*.py` is not done until it has a TOOLBOOK line.
- 2026-11-06: `python3 -I` ignores `PYTHONDONTWRITEBYTECODE`. A root Python
  command run on a remote Machine with `-I` but without `-B` can write
  standard-library `.pyc` files that only root can read (after
  `os.umask(0o077)`). Later sandboxed checks then fail with
  'Permission denied' on a `.pyc` file, recorded as `environment_missing_tool`. Root
  commands the core sends to cells and workers now pass `-B` (commit
  7c993e3d).
- 2026-11-06: pre-landing host proofs run on the core. Four check-cell-only
  test modules cannot pass there: `tests.test_fly_verify` needs a privileged
  Linux cell, `tests.test_brain` and `tests.test_brain_autopilot` need a
  nested-containment provider, and `tests.test_brain_product` needs node. On
  the core their required checks skip, and a required skip counts as
  `protected_acceptance_failed`. Until host-proof routing changes, a spec
  should not name these modules as host proofs.

## Muse Code (headless coding engine) — verified 2026-08-06 against Muse Code 0.1.0

- Binary: `muse`, resolved on PATH; installed at `~/.local/bin/muse`. Vendored
  `--help` / `exec --help` in `corpus/clis/muse.md` (see
  `tools/vendor_cli_docs.py`; `AGENTOS_MUSE_BIN` overrides the binary).
- **Headless one-shot (proven recipe):**
  `muse exec --json --no-session-log --disable-approval --disable-sandbox
  --model muse-spark-1.2 --prompt-file <f>` — run this under the harness's
  outer Seatbelt rather than muse's own sandbox (`--disable-sandbox` avoids a
  double-sandbox conflict); `--json` streams JSONL run events on stdout,
  `--no-session-log` skips the on-disk session log.
- **Offline canary (no network, no auth):**
  `muse exec --provider echo --json --no-session-log ping` — exits 0 and
  echoes the prompt back without touching a provider. Use to sanity-check the
  binary/flags before spending a real Meta call.
- Exit codes: `0` completed, `1` failed-or-cancelled, `2` usage error, `130`/
  `143` on SIGINT/SIGTERM. **Exit 0 means the run finished, not that the work
  is correct** — always inspect the terminal event's payload, not just $?.
- Final message: the `payload.text` of the run's last `run.terminal.*` JSONL
  event (e.g. `run.terminal.completed`) — parse the JSONL stream and take the
  last line with that `payload_type` prefix, not the last line overall.
- Auth: a browser-login session cached at `~/.config/muse/auth.json` (mode
  0600, file-based — no OS keychain involved). `META_API_KEY` in the
  environment takes priority over that cached session when both are present.
- Hermetic engine home: point `XDG_CONFIG_HOME` at a scratch dir to relocate
  muse's whole config/auth/session tree for an isolated run (parallel to
  `CODEX_HOME` for codex).
- Model tiers: `muse-spark-1.2` is the standard privacy tier; the
  `-contributor` suffix (`muse-spark-1.2-contributor`) selects Meta's
  cheaper data-sharing tier — prompts and outputs from that tier get used by
  Meta. Default to the non-contributor id unless the mission explicitly opts
  into data sharing for the discount.
- Docs: `dev.meta.ai/docs/muse-code*.md` — fetchable markdown, useful for
  filling gaps the vendored `--help` text doesn't cover.

## Searching this corpus

`python3 tools/corpus.py search "<query>" [-k 8] [--scope design]` is the human
inspection surface. Trigger-eligible work uses `packet --category ...
--material --stage ... --goal ...`; `shadow` records the same retrieval without
showing it to the model. FTS5 covers tracked corpus/ + docs/ + .claude/skills/;
the ignored .agents mirror never affects index truth. Build/refresh:
`python3 tools/corpus.py build`. Search locally before web research, but skip
retrieval for known defects, accepted parity, routine implementation, or work
already settled by sufficient repository authority.
