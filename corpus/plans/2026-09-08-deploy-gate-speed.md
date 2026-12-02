---
title: Make the exact-main deploy gate fast
source: repo plan
fetched: 2026-09-08
topics: deploy, release gate, gate speed
kind: research
corpus_status: superseded
---
# Make the exact-main deploy gate fast

Status: revised plan, 2026-09-08. Not implemented. Code checked at
`40ee3839`. Start with measurement and balancing under the existing release
contract. Cross-commit reuse is a separate, conditional follow-up because it
changes which executions may authorize a release.

## Current behavior and evidence

The continuous-deploy loop (`agentos/deploy.py`, `fetch_candidate`) selects
the newest `origin/main` head. A landing that arrives during a gate waits for
the next cycle. The current driver already has two optimizations:

- `_candidate_gate_scope` selects registered hermetic tests plus
  `test_structure_ratchet` for eligible changes with complete impact
  evidence. Guarded paths, deferred tests, and incomplete classification
  retain the full gate. Impacted gates run locally without building a Fly
  image. A docs-only addition or edit can already take this path.
- `_cached_gate_receipt` can reuse a green receipt for the **same candidate**,
  bound to its commit, tree, command, and, for impacted proof, current base.
  This is different from reusing lanes across commits.

For a full gate, `_prepare_fly_gate` builds and pushes a candidate image when
offload is available; preparation failure falls back to local execution.
`tools/test_gate.py` has ten canonical lanes. `partition_for_fly` splits each
lane into eligible Linux modules and pinned macOS modules, retaining the lane
number. The inspected manifest has **260 modules**, with **51 in lane 7**
(array index 6). That lane contains many of the Brain suites.

The retained deploy receipts for the original 2026-09-08 16:00–19:30 UTC
sample give these durations. Evidence lives under
`~/.local/state/agent-os-v1/verification-evidence/deploy/<commit>.json`;
candidate prefixes below identify the files.

| Candidate | Verdict | `result.duration_seconds` | Full-gate reason |
|---|---|---:|---|
| `6da3858f6668` | green | 1,348.009 | `impact_deferred` |
| `7a488e24b022` | red | 1,614.676 | `guarded_path` |
| `34bbc21f026f` | red | 1,181.504 | `guarded_path` |
| `e3f3adfe79ef` | red | 1,460.857 | `guarded_path` |
| `34aba9b87870` | green | 1,294.476 | `guarded_path` |
| `939014cc057b` | green | 1,469.606 | `impact_deferred` |
| `c4974792ba6f` | green | 1,516.809 | `impact_deferred` |

Six receipts report nine Fly groups and ten local macOS groups; `e3f3adfe79ef`
reports eight Fly groups, ten macOS groups, and one local fallback. These are
execution groups, not nineteen canonical lanes. Logs also show long remote
groups: `continuous-deploy.error.log` records 1,741 tests taking 1,582.881 s
at 16:52:28 UTC and 1,032.206 s at 17:12:02 UTC.

These are not per-module timings or complete deployment latency. The receipt
timer starts **after** image preparation and stops before service activation.
The Fly success line does not currently include `elapsed=`. Log summaries
cannot establish that `test_brain.py` alone takes six minutes, or how much
time comes from imports, fixtures, machine startup, or local work.

## Outcome and boundaries

- Target under 420 s from admission of an eligible candidate to healthy
  activation for a full gate, and under 120 s for representative docs-only
  changes admitted by the existing impacted path. Record queue/drain delays
  separately; do not report gate-subprocess time as deployment time.
- Preserve scope selection, macOS requirements, test coverage, candidate
  binding, real exit status, red/wedge handling, cleanup, and activation
  checks. Timing targets are performance acceptance criteria, not a new way
  to turn a correctness verdict red or green.
- Keep continuous deploy as the activation path. Do not preempt gates when
  main moves, increase timeouts, or hide infrastructure fallbacks to meet a
  latency target.

## Work package 1: measure, then balance the existing lanes

1. Add structured timing to the actual unittest execution path. The existing
   `_test_duration` only parses the last whole-process `Ran ... in ...` line;
   it cannot produce `module_seconds`. Record module loading and execution,
   including module/class fixtures, without changing discovery or fixture
   lifetime. Record unattributed overhead separately. Partial or missing
   samples are unknown, never zero. Keep progress output and the watchdog's
   liveness behavior intact.
2. Carry measurements through both local execution and the bounded Fly
   worker report, its parser, `ShardVerdict`, and the aggregate verdict.
   Identify samples by candidate/tree, manifest digest, ordered module set,
   execution source, and runtime/hardware configuration. A lane can have
   both Fly and macOS results; a map keyed only by lane number loses data.
   Keep worker execution time separate from create/boot, collection, cleanup,
   and fallback time. Add image-build and activation timing at the deploy
   driver so the complete latency target is measurable.
3. Inventory discovered test IDs before moving suites. `test_brain.py` has
   5,529 lines; `BrainTest` alone defines 84 tests. `test_brain_autopilot.py`
   imports that class and has two subclasses of it. Distinguish imported
   duplicate collection from intentional inherited tests with different
   fixtures. Splitting files alone does not eliminate this work.
4. Split measured slow modules by coherent behavior. Start with classes, but
   split a large class if it still exceeds the roughly 120 s module budget.
   Move shared fixtures into a non-discovered support module and update all
   consumers, including trust, recovery, delegation, server, and autopilot
   tests. Avoid importing concrete test classes just to reuse helpers.
   Preserve intended inherited coverage; document any proven duplicate
   removal. Compare before/after collection with an explicit rename map.
   Update canonical registration and any actual references to moved test
   IDs in the same change. Do not assume every new suite is hermetic.
5. Add `python3 tools/test_gate.py --calibrate <verdict.json...>` as an
   offline proposal command. Use comparable, complete green samples and a
   robust per-module estimate, such as the median of the latest three runs.
   Keep Linux and macOS estimates separate and exclude local fallbacks from
   Linux calibration. Report stale/missing samples and refuse an automatic
   rewrite with incomplete coverage.
6. Propose a deterministic longest-processing-time-first layout within the
   existing ten lanes, accounting separately for Linux and macOS groups.
   Use stable tie-breaking and retain platform pinning. Report the current
   and predicted critical paths and the lower bound from the longest module
   and total work divided by available workers. Default to a dry run; an
   explicit write option updates only `canonical_lanes`, preserving the
   hermetic allowlist. The manifest remains committed and reviewed.

Focused proof: disposable suites exercise timing around setup/teardown,
failure, skips, and import failure; fake Fly transport exercises timing
propagation and missing reports. Calibration fixtures prove deterministic
assignment, complete module coverage, platform separation, rejection of
incomplete input, and unchanged hermetic registration. Compare test
collection before and after splits and run the moved suites and their
consumers. Keep existing gate/deploy rejection tests green.

Performance acceptance: retain receipts for three comparable green full
gates, with complete coverage and source-specific timings. Aim for a longest
execution group below 180 s and complete candidate latency below 420 s.
Report image/coordination costs, fallback runs, and any missed target
explicitly. Measure the existing docs-only path separately; it does not
depend on cross-commit caching.

## Work package 2: keep it balanced

1. Have calibration report drift using comparable samples from nonempty
   groups on the same platform. A slowest-to-median ratio above two can
   prompt inspection, alongside absolute duration and the achievable lower
   bound. Missing history reports insufficient data. Do not make a unit
   test read the host's "newest green verdict": it is mutable local state,
   absent in fresh checkouts, and can keep a corrected layout red based on
   old measurements. Test the calculation using fixed fixtures instead.
2. Recalibrate when measured new or moved suites materially change the
   critical path. No extra release gate or mandatory skill workflow is
   needed for this reporting.
3. Consider more Fly workers only if balancing and suite changes still miss
   the target. `SHARD_COUNT` currently governs the local gate too, and the
   Fly coordinator derives local concurrency from the same manifest. There
   is no independent local count today. A count change must address those
   contracts together, including `agentos/gate_contracts.json` and
   `tests/test_structure_ratchet.py`, and preserve bounded local concurrency
   during full fallback. Compare measured total machine runtime, startup,
   cleanup, and cost before choosing a count; doubling machines does not
   establish cost neutrality. Provisioning or extra spend is not part of
   this plan review.

Acceptance: a fresh checkout can produce and test a calibration proposal
from supplied fixtures without deployment history. Drift is observable and
the measured layout meets the latency target, or identifies the specific
remaining bottleneck and cost of addressing it.

## Work package 3: conditional cross-commit reuse

Only pursue this if packages 1–2 leave a material latency problem. Do not
treat it as a two-day extension of the impact analyzer.

`agentos/test_impact.py:plan_test_impact` finds bounded changed-callable
references and architecture-map test associations. It is not a complete
transitive test-input graph. Its bounds and deferred tests are reasons to
retain a full deploy gate, not evidence that omitted inputs are unchanged.
`tools/fastlane.py:_impacted_lane_gate` does not make this a cache proof.

Before implementation, settle these requirements:

1. **Eligibility and inputs.** Default every execution group to always-run;
   admit reuse only with a demonstrated, bounded input inventory. The
   existing hermetic allowlist is not evidence of cacheability. Include
   test/support code, transitive source, fixtures, docs, assets, schemas,
   tools/subprocesses, import/package discovery, path membership, file modes,
   symlinks, and relevant Git identity. Dynamic or external inputs that
   cannot be captured force execution. A docs-only edit may affect tests:
   `test_docs_consistency` and `test_threat_model` read documentation.
2. **Environment identity.** Include runner/manifest/policy versions, ordered
   module membership, platform, interpreter, resolved dependencies, tool
   versions, and relevant non-secret environment. Never reuse Linux proof
   for a macOS requirement. The Debian `FROM` digest alone is insufficient:
   `tools/fly-gate/Dockerfile` installs additional apt packages and Python
   dependencies with open version bounds. Define and attest the complete
   dependency environment, distinct from the candidate image, whose digest
   changes with source. Git-dependent or uncharacterized host tests remain
   always-run. Global input changes invalidate all affected reuse.
3. **Trusted evidence.** The running deploy driver must validate reuse under
   its own rules; the candidate cannot simply label a skipped lane green.
   Bind each reused result to the candidate's recomputed inputs and an
   immutable, successful original execution from a deployed candidate,
   including its scope, ordered modules, platform, runtime, and evidence
   digest. Store evidence under deploy-driver control, outside paths the
   candidate can overwrite. A deployed aggregate can contain reused results, so
   "deployed only" does not prevent chains. Retain and reference the original
   execution directly. An impacted receipt proves only the modules it ran;
   it cannot seed an entire lane. Missing, malformed, incompatible, or
   mismatched evidence causes execution; known red/wedged results cannot be
   hidden by an older green cache entry.
4. **Release contract.** `PASS:reused` is not a drop-in status today.
   `_gate_execution_summary` has no reuse source, `_gate_verdict` expects
   v1, and `_cached_gate_receipt` has no cross-commit proof validation.
   Use a new schema for verdicts that authorize reuse, with a reader-first
   rollout for the driver, gate, receipts, and consumers. An older driver
   must refuse an unsupported reuse verdict. Emit complete evidence for
   every required group and keep mandatory checks, including the structure
   ratchet, running. Reuse never replaces candidate binding, readiness, or
   activation checks.

Acceptance before enabling reuse: negative fixtures change a transitive
dependency, fixture/doc, dynamic import target, discovered path, file mode,
toolchain, environment, lane membership, and runtime source; every affected
group executes. Reject wrong-candidate, partial, missing, tampered, and
transitively reused evidence without its original proof. Exercise mixed
fresh/reused results, red results, and driver compatibility. First compute
prospective hits while executing the existing gate; only enable reuse after
that comparison and the independent review of the input and release
contracts proposed for this package. Observed agreement alone does not prove
the inventory is complete.

## Order and stopping point

Land timing first, then use its evidence for suite changes and a calibrated
ten-lane manifest. Add the small offline drift report alongside calibration.
Separate those changes so their behavior and speed effects remain reviewable.
Keep the prior manifest available for a normal revert if balancing exposes
order dependencies or host contention; all candidate releases still pass the
existing gate.

Stop when measured deployment latency meets the target. Size any worker-count
change from the remaining bottleneck and resource budget. Estimate reuse
work only after its eligibility and release contract are settled; it is not
required to complete the initial speed improvement.

## Review notes (Claude, 2026-09-08, on the revision above)

Accepted as the plan. The revision corrects three things in the first draft:
the existing impacted path for eligible changes, the same-candidate receipt
cache, and the fact that `_test_duration` cannot yield per-module timing
without instrumentation. Two requests so the plan keeps a decision point:

1. Make the worker-count question a decision, not a reflex. If the
   calibrated ten-lane layout leaves the longest execution group above
   180 s, or complete latency above 420 s, on three comparable green gates,
   that triggers a scaling decision: predict the saving from the measured
   critical path first. More machines cannot shorten an indivisible slow
   module, the image build, or the macOS half. Raise the count only when the
   prediction shows useful savings, and then fix the coupled contracts
   (`SHARD_COUNT`, `agentos/gate_contracts.json`, the local concurrency
   bound) in one reviewed change. A 190-second group inside a 350-second
   deployment already meets the goal and needs no more workers. Measured
   total machine runtime decides cost; it is not assumed neutral.
2. Make shadow measurement the first step of package 3. Define provisional
   input fingerprints per execution group first, then, while the existing
   gate runs, record for each candidate which groups would have been
   reusable, the deployment time that reuse would have saved on the
   critical path, the measurement overhead, and the sample coverage. Decide
   on predicted time saved over a week, not on raw hit rate: reusing eight
   fast groups while rerunning the slowest saves almost nothing. If the
   predicted saving is small after packages 1 and 2, package 3 is dropped.

Hypothesis, not measured: clustered landings from parallel sessions added
queue delay today on top of gate time. Package 1's driver-level timing
(admission to activation, with queue wait recorded separately) will show
how much; no change is proposed for it here.
