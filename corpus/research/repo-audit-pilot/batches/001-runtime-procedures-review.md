---
title: "Batch 001: runtime configuration and operator procedures"
source: repo
fetched: 2026-11-08
kind: research
corpus_status: current
applies: planning,review
---

# Batch 001: runtime configuration and operator procedures

Review date: 2026-11-08. Starting source commit: `c28ae47b30b70bb59dbbdc4de2c29d5e14b5f2bf`.

This is the 20-file runtime/procedure slice of the first batch of 51 paths: 50 regular files plus the CLAUDE alias. The overall batch includes `tests/test_operator_core.py`, read in full by the coordinator; this slice remains 20 files. All 13 tracked `docs/runbooks/*.md` files, four `containers/` files and three root Fly TOML files were read in full: 880 lines at the starting commit. The companion `001-runtime-procedures.json` contains one specific purpose, supported domain, lifecycle, direct relationships, proof references, limits and source/evidence bindings for each file.

The reviewer wrote only these two batch files. The coordinator made the source corrections identified below after baseline evidence capture. Their diffs were re-read and the catalog binds the resulting working-tree bytes. The starting commit remains provenance, not a claim that later edits are committed or deployed. The coordinator's separate C4 documentation commit does not change this slice.

No operational command from a runbook, Docker build, Fly/API call, database query, login, signal, policy mutation or deployment was performed by this reviewer. Referenced tests were read selectively, not run. Static catalog validation is reported separately below. This is a purpose/dependency review with focused consistency checks, not a complete security audit of the large supporting modules.

The catalog is optional reference material. It adds no requirement, blocking rule, proof-selection entry or automatic freshness gate. Severity below describes the original consequence, not a new workflow condition.

## Findings and corrections

Locations in this section refer to the starting commit unless explicitly described as the corrected version.

### 1. High: the SQL recipe promised more protection than its helper provided

`docs/runbooks/core-database-query.md:9-17,29` promised one read-only statement and refusal of writes before reaching the core. `tools/operator_core.py:64-78` checked only the leading word, then sent all supplied text to `psql -f /tmp/agentos-core.sql`. Psql script input could interpret client metacommands after a permitted SQL prefix; the database login does not restrict a client-side shell command. The shared temporary filename also allowed concurrent invocations to replace each other's input. The baseline command did not enable `ON_ERROR_STOP`, so the helper's exit-code contract was incomplete.

`agentos/storage/deploy_state.py:169-211` does provide a separate database boundary: `aos_readonly`, SELECT grants, a read-only default, a 15-second statement timeout and withheld push-token access. `tests/test_deploy_migration_native.py:test_release_creates_a_read_only_login_for_query_evidence` covers that database boundary. Baseline `tests/test_operator_core.py:CoreSqlTest` covered only leading DELETE/UPDATE/DROP and transport construction; it did not cover mixed psql input.

**Correction present, coordinator-owned:** the helper now passes decoded SQL as one `psql -X -v ON_ERROR_STOP=1 -c` argument, keeps `readonly.dsn`, and uses no shared SQL file. The runbook now names the prefix check, database authority and nonzero-error behavior. New disposable fake-client test bodies cover literal shell transport and exit propagation. This review read those changes; it did not execute their tests. The coordinator owns proof, independent review and integration. This does not make the prefix check a complete SQL parser or make every permitted SQL function harmless.

### 2. Medium: the direct-fix plan was computed before the candidate was committed

`docs/runbooks/land-a-direct-fix.md:16-24` asked for `candidate_scope(root, "origin/main", "HEAD")` after editing but before committing. `agentos/release_checks.py:22` aliases that function to `plan_release_impact`; `agentos/test_impact.py:1437-1442` begins with a manifest of committed base/candidate objects. Uncommitted changes therefore were absent from the plan used to choose proof.

**Correction present, coordinator-owned:** commit first, use the existing `tools.release_gate --plan` entry point from the candidate checkout, and repeat the affected plan/proof if another edit is committed. Queue the complete tested commit set. This preserves the existing planner and landing path.

### 3. Medium: an operational gate failure was treated as missing proof mapping

`docs/runbooks/failed-merge-gate.md:29-31` directed every `operational_failure` or blocked scope to a `SUPPORT_CHECKS` entry. `agentos/test_impact.py:1560-1583` distinguishes `focused_proof_missing` from `impact_classification_unavailable`. Operational failures also arise in merge/worktree/provider paths, for example `agentos/runner/merge_train.py:136-187`. A declaration would not repair those causes and could conceal the actual diagnosis.

**Correction present, coordinator-owned:** read the exact scope reason and infrastructure diagnostics; change a declaration only when that is the demonstrated missing coverage. No new gate or fallback was added.

### 4. Medium: the gate runbook omitted failure evidence already retained in receipts

`docs/runbooks/failed-merge-gate.md:32-33` said receipts keep only failing test names. `agentos/deploy.py:405-427,985` retains bounded `failure_output` (up to 2,000 characters per row within 8,000 total); `agentos/gate_reissue.py:174-198` consumes it and falls back for older receipts. `tests/test_gate_reissue.py:836` explicitly covers correction based on retained evidence naming the Build's own files. Some evidence can instead be in a diagnostics artifact, so neither universal output presence nor universal absence is accurate.

**Correction present, coordinator-owned:** read retained output first; distinguish legacy receipts and then use logs or reproduction. The same coordinator edit corrected the PostgreSQL 18 example path and replaced an unconditional post-merge native-deferral recipe with the existing qualified proof route and exact verdict reasons. This review did not execute either route.

### 5. Low: a reports-plane restart was said to bypass the retry deadline

`docs/runbooks/stale-factory-report.md:34-35` said a release restarts the plane and retries at once. `agentos/storage/report_walks.py:323-331` restores `next_at` from saved `finished` plus the failure/success delay. A recent completed failure remains subject to its hourly retry deadline. An interrupted status without a finished time can be due immediately. `tests/test_report_walks.py:324` covers cadence and restart persistence.

**Correction present, coordinator-owned:** describe one hour after failure, 24 hours after success and restoration of the saved due time. Scheduling code is unchanged. This finding was also present in the initial 22-file pilot; it is re-reviewed here rather than counted as a new discovery.

### 6. Low: the stack-dump explanation denied handlers that exist

`docs/runbooks/worker-stack-dump.md:21-22` and `tools/operator_core.py:9-10` said the processes register no signal handler. `agentos/worker.py:259-289` registers SIGUSR1 for a real state root, and `agentos/server.py:4730-4748` registers a Serve handler. This does not establish that every arbitrary PID or startup state is safe to signal.

**Correction present, coordinator-owned:** retain `sys.remote_exec` as the consistent documented recipe and explain that handler availability varies. No handler, signal or running process was changed.

### 7. Medium: the pause recipe confused operational policy with authorization

`docs/runbooks/pause-and-resume-agent-os.md:21-24` said changing any policy while cards are open is refused and inferred no further dispatch from a Brain pause. `agentos/approval_binding.py:118-135` checks only authorizing keys. `tests/test_approval_binding.py:121-134` explicitly verifies that `brain.enabled` does not invalidate the approval binding. Previously approved work or another actor's approvals are separate from Brain activity.

The same runbook promised exact restoration at lines 15-17 but always resumed to `true` at line 27. That changes a previously disabled Brain. Aggregate APPROVED counts at lines 32-33 also cannot attribute approvals to a particular actor.

**Correction present, coordinator-owned:** distinguish authorizing policy, preserve accepted work and other actors, restore the recorded value, and inspect Brain action history for attribution. No policy was changed by this review or by the documentation edit.

### 8. Low: two runtime comments contradicted their own declarations

`containers/core/entrypoint.sh:19` said the supervisor kept root's HOME, while line 24 exported the volume home. Git blame shows the first statement at `07cf8e7ed` on 2026-10-11 and the explicit HOME export at `f2c692c10` later that day. `fly.core.toml:52-53` called 2 GB one quarter of the Machine's memory, while lines 70-72 declare 12 GB.

**Correction present, coordinator-owned:** clarify the HOME handoff and remove the incorrect fraction. Executable shell behavior, VM size and memory settings are unchanged.

### 9. Low: an isolated pass was treated as proof of the earlier failure's cause

`docs/runbooks/release-hold.md:27-28` said a test that passes alone on the core failed under load. A later pass does not establish the earlier environment, inputs or resource state. The existing gate receipts carry distinct failure and infrastructure evidence (`agentos/deploy.py:973-987`).

**Correction present, coordinator-owned:** compare the retained gate inputs, environment, diagnostics and load; state that the isolated pass alone does not explain the failure. This changes the inference, not the proof scope or runtime policy.

The coordinator also found and corrected the same runbook's `context.deploy` field references at baseline lines 17 and 36. I checked `agentos/server.py:228-264`: `_get_infra_status` returns `deploy` at the top level. The record now binds that source evidence. This reviewer did not call the API or claim a live observation.

## Source dates and claim limits

Most runbooks declare `last_proven: 2026-11-07`; `failed-merge-gate`, `land-a-direct-fix` and `stuck-verification` declare 2026-11-08. The index and those three procedures last changed in baseline commit `ab42801c` on 2026-11-08. The other initial runbooks came from `b9a80b99` on 2026-11-07; the factory-report procedure came from `653d793c` the same day. The demonstrated mismatches above existed despite those dates. The coordinator's source corrections do not silently upgrade the dates to new live proof.

`tests/test_runbooks.py:47-57` validates presence, ISO date shape and non-future dates; it does not bind `last_proven` to an execution receipt. Its command/path checks at lines 60-72 are deliberately structural. That is useful existing coverage, not proof that a recovery procedure worked. No additional freshness gate is proposed.

The worker CLI pins explicitly refer to the Mac on 2026-10-07 (`containers/worker/Dockerfile:50-54`), and blame confirms those lines are from that date. This is historical pin selection, not a current Mac parity claim. No current provider version or image inventory was queried. The worker image file later changed on 2026-11-06 for PostgreSQL check-cell support (`e1e86adb`); that does not update the CLI pin date.

The core configuration's check-cell digest is a bootstrap default. `agentos/worker_release.py:74-85` can supply a qualified runtime check-cell pin. The TOML alone cannot prove current check-cell compatibility, deployed image, Machine count, external networking or secret state. A six-hour work-active hold is not a six-hour deployment SLA: gates, locks, disk checks and readiness can still block independently.

`fly.exec.toml:27-30` uses a 5 GB initial volume default, while `tools/fly_exec_provision.py:5-8` documents creation of a 10 GB volume before deployment. These are two provisioning paths with different defaults. Document or align them when that operator flow is next changed; this review does not infer current volume size or require new infrastructure work.

## Redundant and obsolete work assessment

No whole file in this slice is demonstrated obsolete. The three build configurations serve distinct roles: the core preserves durable state and starts the supervisor; workers supply engine and check-cell programs; the gate config selects a candidate-specific proof image. The separate `fly.gate.toml` is used directly by `agentos/deploy.py` and covered by `tests/test_continuous_deploy.py:test_gate_image_is_built_remotely_where_docker_is_absent`. Merging these files merely because they share Python or PostgreSQL would erase useful identity and execution differences.

The runbook index, task recipes and `docs/OPERATIONS.md` overlap in topic but have different jobs: navigation, a bounded recovery sequence and a broader runtime reference. No duplicate page was proposed for deletion. Existing Feature labels and runbook associations remain authoritative in `agentos/feature_registry.py`; the catalog supplements missing associations rather than copying feature titles or pretending supplemental links are canonical declarations.

Two old manual recipes remain conditional: the release-hold clock repair for code before `d0e57583`, and worker bytecode repair for old images. Current `_end_gated_drain`, no-bytecode worker launch and core entrypoint repair already address their causes. Do not repeat those hand repairs without deployed-version/failure evidence. Retaining an explicitly historical diagnostic reference is different from making that repair routine current work.

The initial pilot already describes `stale-factory-report.md`. This alternate batch catalog intentionally re-reviews it. Combining catalogs requires selecting one record for a path, not concatenating a duplicate into one catalog.

## Coverage and authority

| File | Specific supporting role | Meaning owner |
| --- | --- | --- |
| `docs/runbooks/README.md` | Operator task index and authoring convention | operations |
| `docs/runbooks/answer-cards.md` | Decision/approval API recipe and owner channel handoff | attention |
| `docs/runbooks/core-database-query.md` | Read-only database observation route | storage |
| `docs/runbooks/failed-merge-gate.md` | Gate failure classification and recovery | delivery |
| `docs/runbooks/fly-worker-engine-login.md` | Held owner-assisted Codex device login | runtime |
| `docs/runbooks/land-a-direct-fix.md` | Committed candidate plan, proof and queued landing | delivery |
| `docs/runbooks/lost-fly-runs.md` | Lost-supervisor and bytecode incident diagnosis | runtime |
| `docs/runbooks/pause-and-resume-agent-os.md` | Brain policy pause and exact restoration | brain |
| `docs/runbooks/release-hold.md` | Core release hold and parked-candidate diagnosis | release |
| `docs/runbooks/replan-a-build.md` | One bounded planning revision and successor check | planning |
| `docs/runbooks/stale-factory-report.md` | Daily report refresh and freshness recovery | analytics |
| `docs/runbooks/stuck-verification.md` | Interrupted verification journal and decision recovery | verification |
| `docs/runbooks/worker-stack-dump.md` | Heartbeat/startup facts and all-thread diagnosis | runtime |
| `containers/core/Dockerfile` | Persistent core runtime image | release |
| `containers/core/entrypoint.sh` | Mounted-state preparation and privilege drop | runtime |
| `containers/worker/Dockerfile` | Six-engine/check-cell runtime image | runtime |
| `containers/worker/entrypoint.sh` | Credential staging and worker privilege drop | runtime |
| `fly.core.toml` | Core deployment/bootstrap configuration | release |
| `fly.exec.toml` | Per-engine worker deployment template | runtime |
| `fly.gate.toml` | Build-only candidate gate image selector | release |

All 20 files are outside the Python-module inventory owned by `architecture_modules.json`, so their purpose/owner/proof-reference fields belong to the catalog under the existing schema. Domain names use existing Feature registry areas, not invented human maintainers. Module map purpose/owner/test rows were read as supporting context and not modified or duplicated as new module records. Several large supporting modules have unknown canonical purpose/owner fields; this review does not fill them merely because it read one function. `release_checks.py` and the gate manifest still own actual proof selection.

## Validation

Final read-only catalog inspection and whitespace check are recorded below. No referenced behavioral test was run by this reviewer. The catalog's `current` result will mean only that shape, references and selected source/meaning/evidence digests match the observed working tree.


Read-only command: `python3 -B tools/file_purpose.py --catalog corpus/research/repo-audit-pilot/batches/001-runtime-procedures.json --check --json`. The actual child exit was **0**. It returned **20 current records and zero catalog diagnostics** after the coordinator corrections were re-read and rebound. The slice contains 116 typed relationships and 106 evidence references across 68 distinct files, including the 20 selected sources. Canonical feature associations are resolved by the existing lookup; supplementary IDs are catalog-authored.

The two new artifacts passed direct trailing-whitespace/conflict-marker inspection. `git diff --check` returned **0** for the coordinator's tracked changes. `git diff --no-index --check /dev/null <new-file>` emitted no whitespace diagnostic and returned **1** because each untracked artifact differs from `/dev/null`; that status was not treated as a test verdict.
