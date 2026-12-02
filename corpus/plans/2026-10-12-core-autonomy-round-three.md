# Core autonomy, round three (2026-10-12)

Objective: let the core do real work and measure it. Follows
`2026-10-12-core-self-release-workstream.md` (round two). Owner ruling
2026-10-12: do items 1, 3, 4, 5 now; the Brain switch-on (2) after they
complete; cost control (6) deferred.

| # | Item | Worker | Status |
|---|------|--------|--------|
| 1 | Enable core self-release and watch the first automatic core release (attestation, rollback path) | coordinator | after round two lands |
| 2 | Brain on in monitor mode with the backlog-drain goal, then act mode | coordinator, owner go | after 1, 3, 4, 5 |
| 3 | Oracle planning on the core: three ideas through idea → Oracle → spec → run, fix what breaks | agent oracle-proof | DONE: 3/3 Oracle plans completed (codex, 2.5-4.5 min each); 2 merged zero-touch (PR #1238 516a9f90, PR #1239 52ba4d70; 22 and 33 min approval→merge, 13 min of it queued by the 3-mission repo cap); 1 FAILED at review: the gpt-4.1 grade scorer gave specification_compliance 0.084 against the reviewer's own confirmation (unfixed). Fixed in 65300bdb: cooccurrence_rebuild held the writer lock 37 s (false "effect failed" + false heartbeat-dead card) and merged worktrees were never cleaned (13 left). Open: the scorer can fail a correct change; codex review `oracle.transport_unavailable` on the core led to a same-engine review recorded `independently_reviewed: not_recorded` yet merged; kimi `egress.linux_identity_busy` once; wrong recovery hint on merged missions; uninformative merge commit messages. |
| 4 | Zero-touch scoreboard: missions started, merged without touches, idea-to-live time, Fly minutes and dollars per merge, nightly-gate reds, in the scoreboard report | agent scoreboard | landed 34170501 (`autonomy` block on the System view; price table dated 2026-10-12, marked estimate) |
| 5 | Readiness latency on the core: the readiness route takes 0.3-4 s against a 100 ms budget; make it answer within budget honestly | agent readiness-latency | landed eabf0432 ("Serve readiness from a background probe so the route answers within budget") |
| 1b | Self-release follow-ups: build context modes + image import smoke + watcher starts a stopped Machine (aa351b7d); build stamp named by the image (dfd4dfb0); children start with -P so the deploy checkout is never on the import path (71567f51) | coordinator + agent | landed; first automatic release still to be observed |
| 7 | Muse: default `muse-wonder-contributor`, Wonder in rate card and at the agentic tier, Muse in the allocation lottery, canary reports lack of access as authentication (owner ruling 2026-10-12) | agent muse | landed ea71479b; `fly-muse` host row added on the core, worker image pinned, worker volumes 10 GB; owner: Wonder access on the Meta account + worker login (device code) |
| 6 | Cost control (daily cap from data, page at 80%) | deferred by owner | not started |

## Owner rulings for the Brain switch-on (2026-10-12 late)

- Act within envelopes: `brain.enabled=true`, `brain.mode=monitor`,
  `brain.autonomy=standard_auto`; authority from the standing Goal grant
  (backlog drain, coordinator authorizes it as the owner in the cockpit).
- Parallelism: `admission.max_concurrent_per_repo=6`;
  `engine.slots=claude=4,codex=4,grok=2,kimi=2,opencode=2,muse=2`.
- Fly budget: `fly_exec.daily_machine_minutes=1500`.
- Hosts: all available: Fly claude/codex/kimi/muse, jamburgr over SSH from
  the core (key authorized 2026-10-12, route via the tailscale proxy), grok and
  opencode Fly workers once the owner logs them in; jammy stays the Mac gate.
- Tokens exposed in worker transcripts: owner not worried, no rotation.
- grok/opencode workers: code gap fixed 62040df8 (pinned executables on
  workers, volume-copy canary); volumes grown to 10 GB; owner stages
  `XAI_API_KEY` and `OPENCODE_API_KEY` as Fly secrets, then the coordinator
  runs `tools/fly_exec_provision.py --image <fleet image> grok|opencode`
  (repin + secret apply), adds the `fly-grok`/`fly-opencode` rows, and runs
  the canaries. Driver self-reconciles interrupted gates: e54a5779.

## Results

(filled in as items land)
