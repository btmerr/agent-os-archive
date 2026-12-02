# Deslop missions M3–M6 — ready-to-queue idea texts

**Date:** 2026-07-30 · **Status:** retired; the bounded deslop emitter is
implemented, so the commands below must not be replayed. The live graph is the
queue.

Historical note: serve was down when prepared, so
these were not submitted. Run each command from the repo root when the
pipeline is up (any session; attributed actor keeps gating unstalled).
Source plan: the saved deslop program (L1–L4); M1/M2 already landed
(`5d1ed22`, `cf6902d`).

## M3 — slop advisory on Evidence + per-engine scoreboard panel (L1 Phase A)

```bash
python3 tools/mcpcall.py queue_idea '{"repo_root":"/Users/owner/agent-os-v1","actor":"claude-deslop","tags":["deslop","adversarial-review"],"text":"Attach deterministic slop deltas to mission Evidence and add a per-engine scoreboard slop panel (advisory only). After verification, compute erosion and verbosity deltas between the mission base commit and the candidate head, restricted to the missions changed files, by importing the measurement functions from tools/slopcheck.py (already deterministic and version-stamped). Record {erosion_delta, verbosity_delta, high_cc_delta, flags_by_rule, slopcheck_version} in the Evidence payload. The scoreboard gains a per-engine panel aggregating these deltas for settled missions, following the existing shadow_review panel pattern. HARD CONSTRAINTS: advisory only, never gates or blocks anything; no policy keys in this mission (promotion to binding is a later owner Decision); fully deterministic, no LLM involvement; slopcheck stays stdlib-only; Evidence payload additions are small numbers plus a bounded flags-by-rule dict, never file lists or diffs. Success is observable: a settled missions Evidence payload contains the delta block, and the scoreboard JSON exposes the per-engine aggregation with slopcheck_version. Verification: focused unittest modules for the evidence assembly and scoreboard changes."}'
```

## M4 — server.py route-dispatch slice 1 (GET product/static zone)

```bash
python3 tools/mcpcall.py queue_idea '{"repo_root":"/Users/owner/agent-os-v1","actor":"claude-deslop","tags":["deslop"],"text":"Extract the read-only product/static GET routes in agentos/server.py into a declarative dispatch table to shrink the do_GET erosion sink (currently CC 158, and do_POST CC 183; slopcheck measured the route ladders as the repositorys top complexity-mass concentration). Scope: ONLY the unauthenticated-read zone of do_GET — static assets (html/js/css/fonts/icons) and the /api/v1/work, /api/v1/builds, /api/v1/library read routes — becomes a module-level table of (method, exact-or-regex pattern, handler) rows dispatched by a single small loop; each handler is a small function. The identity/CSRF/bearer auth ladder ORDER MUST NOT CHANGE and stays explicit: this slice only reorganizes routes that sit entirely below the existing identity gate; the webhook, agent-API, and CSRF zones are untouched (slices 2-3, later). Replace the source-position auth-order assertions in tests/test_work_product_api.py (post.index string comparisons) with behavioral tests: CSRF-less POST to a product route returns 403, a valid-HMAC webhook bypasses only identity, GET product routes require identity. docs-consistency: no route semantics change, so doc tables stay as-is, but include the test module in writable_paths. Acceptance: full suite green; python3 tools/slopcheck.py agentos/server.py shows do_GET CC strictly reduced and repository erosion delta negative; no behavioral change to any response (existing route-contract tests unmodified except the auth-order rewrite)."}'
```

## M5 — deslop idea emitter (L3, bounded housekeeping)

```bash
python3 tools/mcpcall.py queue_idea '{"repo_root":"/Users/owner/agent-os-v1","actor":"claude-deslop","tags":["deslop"],"text":"Add a bounded recurring deslop-idea emitter to service housekeeping (deslop plan L3). On the existing housekeeping cadence, run the hotspot ranking from tools/slopcheck.py (mass x file-churn, --churn-since the last emitter run or a bounded window) over the repository; for the top targets, append queued Ideas tagged deslop whose text is generated deterministically from the measurement: target function(s) with path:line, current CC/mass/churn numbers, the acceptance bar (suite green, erosion delta negative on the target, verbosity not worse, the named function no longer above CC 10 or split at natural seams), and envelope bounds. Rate-limit with two new policy keys: deslop.max_open_ideas (default 3) and deslop.emit_enabled (default false so the owner turns it on deliberately). NOTE for the planner: new policy keys mechanically require the settings.html category wiring and regeneration of the response_shape fixture — include agentos/policy.py, agentos/web/settings.html, tests/fixtures/response_shape_contract.json, and the settings test in writable_paths or the mission dies on a path violation. Dedupe: never emit a target that already has an open deslop-tagged Idea or an active mission touching the same file; retired ideas do not resurrect. Enforcement-layer targets (service/transitions/workflow/invariants/graph) are emitted with an explicit needs-strong-tests warning line instead of a refactor instruction. Deterministic, no LLM. Success observable: with the policy enabled in a test, housekeeping appends at most max_open_ideas deslop Ideas with measurement-derived text; disabled by default in production."}'
```

## M6 — deterministic autofix rule pack (L4)

```bash
python3 tools/mcpcall.py queue_idea '{"repo_root":"/Users/owner/agent-os-v1","actor":"claude-deslop","tags":["deslop"],"text":"Create a deterministic slop-autofix rule pack mirroring tools/slopcheck.py flag rules as ast-grep rewrite rules under tools/slop-rules/ (identity comprehension to constructor call, boolean-return ladder to return expr, assign-then-return inline, compare-to-bool-literal simplification, len-zero-check to truthiness), plus a small runner tools/slopfix.py that applies them via ast-grep scan --update-all restricted to given paths, re-runs slopcheck, and refuses to leave the tree if verbosity did not improve or if git diff shows changes outside the given paths. Record the ast-grep binary dependency in docs/DEPENDENCY_POLICY.md under the slopcheck owner grant (dev-tool only, never imported by agentos/). Rules must be idempotent (second run is a no-op — enforced by a test fixture pair: sloppy input, expected output,再run stability). The runner never runs in CI or the gate; it is invoked inside deslop missions whose own verification commands prove the suite stays green. Success observable: fixture files transform exactly and idempotently; slopfix exits nonzero on out-of-scope modification."}'
```

## After queueing

`python3 tools/mcpcall.py list_queued_ideas` should show all four tagged
`deslop` with actor `claude-deslop`. Plan/approve through the normal flow;
M3 and M5 touch enforcement-adjacent surfaces and deserve high-tier review
regardless of size (AR-9).
