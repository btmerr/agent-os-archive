# Autonomy-first backlog review (2026-10-13)

Owner request (Brian, 2026-10-13 evening): review every backlog entry and
prioritize the ones most likely to let Agent OS run autonomously without
coordinator help; pausing the Brain and fixing directly is allowed when it
materially improves performance.

Method: the 86 actionable Idea heads in btmerr/agent-os-v1 (`/backlog` on the
core at 2026-10-13 18:10 UTC), read against what actually blocked the drain
today (`corpus/plans/2026-10-12-core-self-release-workstream.md`, Results).

## What blocked autonomy today (observed, not from the backlog)

| # | Blocker | State |
|---|---------|-------|
| 1 | The Operator's mechanical progress pass refuses to act on a plan target whose action class is already *graduated* on the trust ledger (`ledger_authority_unsupported`), even under an authorized repository grant. Planning then happens only in the model's own turn: one slow LLM turn per action. | open, design |
| 2 | Planning jobs fail and stay stuck: Oracle `reply_schema_invalid`, `spec_readiness_blocked` (correction not preserved on long Ideas), Fly start race (fixed 9c668c7d), `job_reconciliation_required` needing a manual reconcile+retry (done by hand three times today). | partly fixed |
| 3 | Serve memory: scoreboard and integrity walks (policy off), recovery hints loading a 1.2 GB index snapshot (8ed224f5), the snapshot itself (Idea queued). The memory guard is a script that dies on every restart. | partly fixed |
| 4 | Per-target cost in the pass: mission list per candidate (18f12fc1), dependency origins per candidate (b827558b). | fixed |
| 5 | Stale state across releases: the brain child imported the deploy checkout (7e6e44f7), driver caches (Idea queued), startup-build field (Idea queued). | partly fixed |
| 6 | 21 of 60 targets skip with `plan_dependency_unmet`: Dependencies lines pointing at retired or never-landed work. Nothing grooms them. | open |
| 7 | journal_heads lock timeouts under load: the Brain lost a status write, an Idea post failed with 500 right after a release. | open (backlog QN9V6GZM) |
| 8 | Readiness reports every engine unobserved after each restart, so the app shows "Unknown" and work waits for the first canary refresh. | open (backlog 5XB7RQ5Q, X6AQ20GF) |
| 9 | Every self-release interrupts in-flight turns and runs. | open (backlog 5SBG925F) |

## Tier 1: fix directly, Brain paused (each is a bounded change the mission path would be slow or unsafe for)

1. **Grant precedence in the progress pass** (observed #1). When the active Goal holds an authorized repository grant that covers the target, the pass acts under that grant even if the class is graduated; the grant's decision and answer ids are the revocation fact the lock needs. Files: `agentos/brain_progress.py` (`prepare`), `agentos/brain_delegation.py` (`delegated_provenance` ordering). Authorization-adjacent: tests must show a revoked or expired card stops the pass.
2. **Automatic planning-job recovery** (observed #2; backlog GG1E66Z1, 0V4R509B). A job in `error` with `reconciliation_required` is reconciled and retried by the worker's housekeeping tick up to the Goal's planning retry budget, with the disposition recorded; stuck Ideas re-queue. Today this is three manual API calls per job.
3. **Dependency grooming** (observed #6). Ideas whose Dependencies entry resolves to retired-without-landing or unresolvable work get one `groom` retirement with the exact reason (the retirement prefix already exists in `brain_delegation._GROOM_RETIREMENT_PREFIX`), so the cohort holds only plannable Ideas. Owner-visible as a Library row, reversible by re-queue.
4. **journal_heads contention** (backlog QN9V6GZM, observed #7). Establish the holder (startup reconcile, housekeeping sweep) and bound it: smaller transactions or a deferred sweep while startup reconcile runs. Without this, every restart has a window where Brain writes and API posts fail. Outcome: the first attempt (holding the Driver's deferral sweep until startup) was reverted the same day; `test_recurring_housekeeping_alone_wakes_resident_brain_from_settled_wait` requires that sweep before startup, and the gate made it wait to timeout. The lock holder still needs bounding; QN9V6GZM stays open.
5. **Readiness truth after restart** (backlog 5XB7RQ5Q + X6AQ20GF, observed #8). Fall back to the newest durable `engine.canary` observation when the process-local cache is empty. Small, already specified in the Idea text.
6. **Durable memory ceiling** (observed #3, backlog HJJHZYE4 items 2-3). Replace `/data/tmp/memguard.sh` with the serve heap monitor: above a policy ceiling, serve writes its heap report and exits for the supervisor to respawn; the integrity and scoreboard walks stay off on the core until the Idea bounding their retained state lands.
7. **Retire stale backlog Ideas** so the Brain does not spend turns on done work: 3TYYKWT9 (container lifecycle, shipped), 5FXCVF3M (writer fence, shipped as the jammy handover fence; keep only the PostgreSQL lease part if still wanted), 7ARF3R8E (undeclared-lane contract, shipped: `test_architecture_contract` canonical coverage), JNDNK52E (candidate declarations, shipped ba5a6188), TNF8PHZ0 items 1-2 (gate Machine ids and sweep, shipped e54a5779), C6G9B5YM (app already points at the core; keep only if a recovery URL is still wanted), ENK2EXYP and 0MTQH9HM (fixture repair and the owner-setting successor: verify on main, retire if landed), MRSF7CE8 (verify the codex model pin; retire if applied).

## Tier 2: route through Agent OS missions (bounded, well specified, no safety change)

- DE7A1258 reviewer reply schema; WQGHAJ1G approval card for planner-reply missions; ZBPC292Q retry evidence scope; XX37YYGK gate watchdog counts child CPU; B1W2V3KS canary evidence retention; J3BDJEX4 capacity release on cancelled runs; V4M1KBSN spec lint at publication; H1621E07 consumer coverage in impact selection; XKAMSF74 corpus ranking (test_corpus red); YYM5DGDE owner Answer wakes the Operator (now covered for the grant card; keep for exact decisions); N5QCH91G supervisor hardening; VZHSD3BC Kimi session continuity; today's queued Ideas (log-signal monitor, stale driver caches, startup build, index snapshot bound, picker).

## Tier 3: autonomy-relevant but large (plan first)

- 5SBG925F hot restarts that never interrupt work (observed #9): the single biggest remaining autonomy gap once Tier 1 lands, because the core self-releases several times a day.
- C5H7K0WR explicit host roles; NBG83N7X Program dispatcher; 8GTX0Q7A, 9THG99JE, WH6J75B4 (browser proofs and decision list under load).

## Not autonomy: product epics

PX01-PX11, C01-C13, E02-E30 (62 of the 86 heads) are product and commercial epics. They are the Brain's long tail once the drain works; they do not improve autonomy and should not outrank Tier 1.

## Recommendation

Pause the Brain (`brain.enabled=false`) for the Tier 1 work, land items 1-7
directly with focused proofs, release, then re-enable autopilot. Expected
effect: the pass acts on every adoptable target instead of skipping, failed
planning jobs recover themselves, the cohort contains only plannable Ideas,
and restarts stop losing writes. Tier 2 then runs through the Brain as the
first real drain.
