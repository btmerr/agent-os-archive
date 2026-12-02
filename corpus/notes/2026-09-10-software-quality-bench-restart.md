# Restarting the Software Quality Bench

Written 2026-09-10. Plan authority stays
`corpus/notes/2026-08-13-software-quality-bench-plan.md`; this note is the
operator runbook for picking the work back up. Nothing in the code needs
rebuilding. The bench stopped at the smoke stage.

## Where it stopped

| Item | State |
| --- | --- |
| Tooling | Landed on main: `tools/software_eval.py` (`prepare`, `broker`, `run`, `resume`, `report`, `compare`), `tools/software_eval_cell_driver.py`, `tools/software_eval_fly.py` (Fly cell driver + composite Fly backend, 2026-09-01). |
| Task suite | Qualified 2026-08-30: 8 deterministic tasks (2 Go, 2 Rust, 2 JavaScript, 2 TypeScript). Frozen public manifest at `~/.local/state/agent-os-v1/software-eval/manifest.json`; `fixed-specs.json` and `task-layouts.json` beside it (2026-08-31). |
| Judge key | `GROK_API_KEY` minted 2026-09-03 (jamburgr#724 closed); file `~/.local/state/agent-os-v1/grok-api-key`. |
| Fly token | `~/.local/state/agent-os-v1/fly-api-token` (read by the Fly backend). |
| Smoke | `exp/sweqb-smoke-1` ran 1 of 4 arm/track cells on `0xERR0R__blocky-2016` (fixed_spec x direct_codex) on 2026-08-31. The other three cells never ran. |
| Pilot | The 96-cell pilot never started. No `software_eval_experiment`, `software_eval_cell`, or `software_eval_run` Evidence exists in the production graph. |
| Local Docker | colima profile `sweqb` (created 2026-08-24) still holds the 8 pinned `sweb.eval` task images (74 GB). It is only needed for the local-Docker path; the Fly backend does not use it. |
| Ideas | WP 1-3 ideas (01M0QZF7..., 01M0QZF87..., 01M0QZF8F...) have stale `planning` heads from the mission lane. The plan says qualification and the pilot are operator actions, never missions. |

## Decisions to make before restarting

1. **Backend.** Fly composite backend (recommended: no local VM, cells run
   remotely, `--fly-cell-images` on `run`) or local Docker on colima `sweqb`
   (keeps 79 GB on the Mac). Delete `sweqb` only after choosing Fly.
2. **Task sign-off.** The plan gates the pilot on the owner signing off the
   eight qualified tasks in `manifest.json`.
3. **Budget.** 48 direct-Codex cells plus 48 Agent OS missions, plus Grok
   judge calls. Codex quota is the practical limit; cells pause on quota
   (`quota_paused`) and `resume` continues them.

## Runbook

All commands from a clean checkout of `main`, as the operator, never as a
mission. `STATE=~/.local/state/agent-os-v1`.

1. Preflight (about 30 minutes).
   - Docker for the Fly image build: `docker --context colima info` must
     succeed (the default colima VM builds and pushes cell images).
   - Manifest still validates: `python3 -c "from tools.software_eval import validate_manifest; import json,pathlib; validate_manifest(json.loads(pathlib.Path('$STATE/software-eval/manifest.json').read_text()))"`
   - Broker smoke: `python3 tools/software_eval.py broker --manifest $STATE/software-eval/manifest.json --task-id 0xERR0R__blocky-2016 --port 0` starts and serves one task.
   - Judge key loads: `GROK_API_KEY` from `$STATE/grok-api-key` in the
     environment of the run (never printed, never committed).
2. Finish the smoke (1 to 2 hours). One task, all four arm/track
   combinations, so grading, the blinded judge, and resume are proven end
   to end before any pilot spend:
   `python3 tools/software_eval.py run --experiment-id sweqb-smoke-2 --manifest $STATE/software-eval/manifest.json --fixed-specs $STATE/software-eval/fixed-specs.json --output-root $STATE/software-eval/exp --evidence-graph $STATE/graph.sqlite3 --only-task 0xERR0R__blocky-2016 [--fly-cell-images <registry.json>]`
   Then `python3 tools/software_eval.py report sweqb-smoke-2 --graph $STATE/graph.sqlite3`
   and check: hidden-test verdicts parsed from logs (not exit codes), one
   judge verdict per cell, `false_block` / `escaped_defect` / `incomplete`
   classified, and `resume sweqb-smoke-2` is a no-op when complete.
3. Owner sign-off on the eight tasks (decision 2 above), recorded in the
   plan note's Status line.
4. Run the pilot (4 to 8 hours wall time, resumable):
   `python3 tools/software_eval.py run --experiment-id sweqb-pilot-1 ...` with
   the same flags minus `--only-task`. On quota pause or interruption:
   `python3 tools/software_eval.py resume sweqb-pilot-1`. Cells are isolated
   and idempotent; never edit records by hand.
5. Report and land: `report sweqb-pilot-1 --graph ...` writes the projection;
   put the advisory report in `corpus/notes/` and land it through
   `tools/operator.py land`. Evidence stays immutable in the graph.
6. Housekeeping: retire the stale WP planning heads with a reason pointing
   at this note; update the plan's Status line; delete colima `sweqb` if Fly
   was chosen.
7. Later, per the plan: two complete repeat experiments before any
   release-blocking decision. The deploy gate stays unchanged until then.

## Things that bit us and will bite again

- The bench is operator work. A mission cannot run Docker or Fly cells
  inside the executor sandbox; do not queue it as a mission.
- Keep gold patches and hidden tests out of prompts, worktrees, logs and
  Evidence; `validate_manifest` refuses a manifest that carries them.
- SWE-bench-Live/MultiLang has one split per language and decides pass/fail
  by parsing test logs. Container exit codes are not verdicts.
- Disk: cell scratch and images are large. Check free space before a pilot
  (the Mac hit 100% on 2026-09-10 from an unrelated cache).
