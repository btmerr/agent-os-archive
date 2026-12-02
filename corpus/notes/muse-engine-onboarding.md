# Muse engine onboarding — sixth engine

Historical onboarding record: Muse Code entered beta on 2026-08-05, when this integration used Muse Spark 1.2 (`muse-spark-1.2`). Current default-model authority is `MUSE_DEFAULT_MODEL` in `agentos/runner/muse.py`; do not treat the initial onboarding pin below as current routing policy. Headless runs use `muse exec --json`.

## Onboarding missions M1–M5

Five PR-visible missions made `muse` the sixth engine after codex, claude, grok, kimi, and opencode:

| # | Scope | PR-visible change |
|---|-------|-------------------|
| M1 | Adapter | `agentos/runner/muse.py` — `MuseAdapter` (`muse exec` JSONL, `--prompt-file`, model `muse-spark-1.2`, exit codes 0/1/2/130/143) |
| M2 | Registration | `agentos/cli.py` (engine construction), `agentos/engine_health.py` (canary + auth probe), `agentos/doctor.py` (candidates), `agentos/mission.py` (review ineligibility) |
| M3 | Policy slots + posture | `agentos/policy.py` + `tools/deploy_posture.env` — `engine.slots` adds `muse=1`; posture is executor-only and review-ineligible (see below) |
| M4 | Vendored CLI docs | `corpus/clis/muse.md` (vendored `muse --help` / `muse exec --help`) + `tools/vendor_cli_docs.py` + `corpus/TOOLBOOK.md` |
| M5 | Operator skill | `.claude/skills/muse-code/SKILL.md` — headless recipe, exit codes, JSONL shape, offline canary, hermetic home, tier rule |

Pricing for both tiers is recorded in `docs/COST_MODEL.md`; the skill is the operator recipe.

## Engine posture

- **Executor + Brain Oracle** — Brain uses bounded fresh planning turns with
  shell, writes, and web tools disabled. Muse `exec --session-id` is not a
  documented resume contract, so graph-side role context is the only durable
  continuity authority; independent review remains ineligible.
- **Review-ineligible** pending a recorded promotion decision (`REVIEW_INELIGIBLE_ENGINES` in `agentos/mission.py` includes `muse`, same precedent as grok/opencode/kimi).
- **Slot 1** — `engine.slots` default `codex=1,claude=1,grok=1,kimi=1,opencode=1,muse=1`.
- **Historical tier decision:** the 2026-08-07 ruling selected standard
  `muse-spark-1.2`. The later owner rulings recorded in
  `agentos/runner/muse.py` approved the contributor tier on 2026-08-28 and
  selected `muse-wonder-contributor` on 2026-10-12. Pipeline prompts and
  outputs may be used by Meta under that tier. Explicit overrides remain
  available; `MUSE_FALLBACK_MODEL` is an explicit choice, not an automatic
  fallback. See `docs/COST_MODEL.md` for the current routing context.
- **Offline echo canary** — `muse exec --provider echo --json --no-session-log ping` (no auth, no network); health marker is `run.terminal.completed`.

## Containment

- **Inner sandbox disabled under harness Seatbelt** — `MUSE_CONTAINMENT_ARGV` (`--no-session-log --disable-approval --disable-sandbox`); verified 2026-08-06 that `muse exec` exits 0 under outer `sandbox-exec` with these flags.
- **Hermetic `XDG_CONFIG_HOME` engine home** — `state-root/muse-home` with `muse/settings.json` (`schema_version: 1`); isolates runs from `~/.config/muse/auth.json`, personal skills, and observer agents. Extra writable allowance via `sandbox_extra_writable`.
- **Untrusted workspace so repo skills/rules do not load** — `--yolo`/`--trust-workspace` never used in pipeline; `hermetic XDG_CONFIG_HOME engine home` plus `inner sandbox disabled under harness Seatbelt` complete the containment model.
