---
title: A Build's pre-landing merge gate failed
when: a DRAFT_READY Build shows "Pre-landing gate failed" with module names
last_proven: 2026-11-08
---

# A Build's pre-landing merge gate failed

The gate composes the pull request onto current main and runs the impacted
checks. A failure is either the Build's own change, main itself, or the
environment. Find out which before acting.

## Steps

1. Reproduce locally. Make a worktree at origin/main, merge the PR head with
   `git merge --no-ff <head sha>`, and run the failing modules with the
   PostgreSQL-capable interpreter and a clean environment:
   `env -i PATH="$PATH" HOME="$HOME" PYTHONPATH="$PWD:$PWD/tests" AGENTOS_STATE_ROOT=$(mktemp -d) <python> -m unittest tests.<module>`.
2. Run the same modules on origin/main alone.
   - Main fails too: fix main (`land-a-direct-fix.md`). Gates on other Builds
     re-arm on the new base by themselves.
   - Only the composition fails: the Build's change is at fault. Agent OS sends
     one automatic correction per lineage (`delivery.gate_corrective_requested`
     on the Build); wait for it before replying yourself.
   - Neither fails locally: compare platforms. A test that passes on macOS can
     fail on the Linux check cells (for example, `/bin/sh` is a link to dash).
     Prove on the core in a throwaway clone of `/data/agentos/core-release-source`
     as the `agentos` user.
3. Read the scope reason and infrastructure diagnostics. Missing coverage may
   require a valid declaration or a real consumer test in the candidate.
   An infrastructure failure instead needs its named environment or transport
   remedy. Do not add unrelated `SUPPORT_CHECKS` entries to conceal either case.
4. Current receipts can retain bounded `failure_output`, which the corrective
   replan consumes. Older receipts may have only failing names. Read retained
   output first, then the core log (`fly logs -a agentos-core`) or a reproduction.
5. A failing tool proof such as `tools/postgres_github_runtime_proof.py` runs
   directly, not through `prove`: use the PostgreSQL-capable interpreter and
   pass `--postgres-bin /opt/homebrew/opt/postgresql@18/bin` on a Mac with that
   PostgreSQL 18 installation.
6. `textual_conflicts` only in `tools/slopcheck_baselines.json` means main
   re-recorded the same hotspot after the Build's base. Ask the planner for a
   revision on current main that re-records from the composed tree
   (`replan-a-build.md`).
7. A new test module that fails `tests.test_test_impact`
   (HermeticModulesMarkerScanRegressionTest) is registered as hermetic but
   names a forbidden marker, for example `state_root`. Ask for the marker to go,
   or for the module to leave the hermetic lanes.
8. Read the verdict's native deferrals and their exact reasons. A deferral is
   not a passing check. Use the declared qualified proof route for the exact
   candidate and record its result; do not infer native coverage from merge alone.

## Verify

- The Build's PR merges, or its corrected successor is planned.
- `python3 tools/operator.py core-sql "select state from agentos.missions where id='<build id>'"` shows MERGED.
