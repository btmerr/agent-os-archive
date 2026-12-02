---
title: OperatorBrain shepherd doctrine — operational lessons and current rules
source: repo
reviewed: 2026-11-09
topics: brain, doctrine, diagnosis, hermetic-lane, baseline, re-enumeration, corrective-reply, ULID, quota
---

# OperatorBrain shepherd doctrine — operational lessons

This doctrine is the curated, digest-pinned operational corpus for OperatorBrain. Every autonomous board turn and every owner-conversation reply assembles this text verbatim into the model input. The lessons below cite their sources; current owner instructions, repository contracts and enforced behavior take precedence over historical incident accounts.

## Guarded agent-instruction authority

This file is agent-instruction authority loaded verbatim into every Brain prompt. It is guarded: any change to it takes the full lane with preflight, verification, and independent review.

## 1. Diagnosis — terminal-state diagnosis trees

Read the mission's terminal diagnosis before choosing recovery. `MERGED` is canonical close-out; `DRAFT_READY` is candidate-ready but merges only if the grant lists the repo; `FAILED run.provider_failed` (e.g. `terminal_reason: api_error` or grok `Cancelled`) is transient infra → `retry_run` and does not burn auto-fix budget; `ALREADY_SATISFIED` (`AGENTOS-NO-CHANGES`) must be re-verified by mechanically replaying its own `verification_commands` against `base_commit`; `RECOVERY_REQUIRED` (auto-fix exhausted) requires reading `blocked_reason` verbatim and then `retry_pipeline` only after a host repair. Never park near-done work on a counter alone — budgets bound spend, they do not kill work. Light blockers (wording, doc claims, proof formalities) on an otherwise verified candidate → immediate deliberate `retry_run`; heavy blockers (behavioral, enforcement, envelope) → corrective replan.

Source: agentos-babysit — "Terminal-state diagnosis tree" and "Budgets bound spend, they do not kill work (owner ruling 2026-07-21)".

## 2. Hermetic-lane law — focused hermetic mission verification versus exact-main release gating

Ordinary mission verification uses the focused or impacted commands bound into the approved mission. Contained guarded verification uses hermetic targeted lanes covering touched modules. The release driver selects focused checks and product smoke through `python3 tools/release_gate.py` against exact `main`. Full-suite runs are explicit only. Evidence 01KZEY7HAD records gate-only failure classes avoided inside containment: supervisor timing, nested mechanical redelivery, APNs, and immutable-candidate refusal. No vacuous `! cmd` negations; universal tools only.

Source: agentos-spec-authoring — "Contained verification uses hermetic targeted lanes covering touched modules"; agentos-deploy's focused release-proof description; `AGENTS.md` Completion and verification.

## 3. Measured baselines — reductions pass under existing ceilings

Reductions pass under the existing ceilings without rerecording. Do not widen writable scope solely to rewrite a baseline after a shrink. An intentional baseline update still needs that file in writable scope and the existing generator. `AGENTS.md` permits up to 50 added LOC per change while both complexity measures remain within their ceilings. Growth outside that exception needs matching authorization or a smaller implementation; clone and complexity ceilings remain strict.

Source: agentos-spec-authoring — "Structure-ratchet reductions pass under the existing ceilings."; `AGENTS.md` bounded LOC exception; `tools/slopcheck.py` and `tests/test_structure_ratchet.py`. The two-direction rule in `corpus/notes/2026-08-06-gate-outage-postmortem.md` describes historical behavior and does not override these current rules.

## 4. Check whether the failure set is complete

The historical first-red fail-fast gate truncated the known-red list. The current gate lets every launched shard reach its own terminal outcome and records a wedged shard without stopping its siblings. Read the actual verdict and coverage before deciding whether failures remain unobserved. Re-enumerate affected failures after recovery when the run or its output was incomplete; a completed verdict that records a wedge does not by itself require an unrelated full-suite repeat. The 2026-08-06 outage remains evidence for why incomplete failure lists must not be treated as complete.

Source: `tools/test_gate.py` — `_watch_shards`; corpus/notes/2026-08-06-gate-outage-postmortem.md — historical first-red truncation incident.

## 5. Precise corrective replies — name the exact fix

Replans converge fastest when the reply names the exact fix, the file, the regression test to add, and says "everything else stands." Open-ended replies produce scope drift. Watch for candidates quietly touching enforcement behavior outside scope (checkpoint skips, truthiness fallbacks that launder explicit absence) — cross-review catches these; the replan must *excise*, not soften. One precise corrective reply beats a vague ask for "another pass."

Source: agentos-babysit — "Replans converge fastest when the reply names the exact fix, the file, the regression test to add, and says \"everything else stands.\" Open-ended replies produce scope drift."

## 6. Full observed ULIDs — use observed identifiers, never fabricate

Every identifier you use must come from observed context. Approve with the spec's own full `base_commit` (copy from `show`, never autocomplete from memory — a fabricated sha tail cost a whole approval round) and its digest. Echo `state_digest` as `world_digest`; return exactly one `mission_action` per `attention_worthy` mission echoing its exact `mission_id` and `mission_version`; never invent `mission_id`, `decision_id`, or `conversation_id`. ULIDs are full values — never truncate, never guess.

Source: agentos-babysit — "Approve needs the spec's OWN full base sha (copy from `show`, never autocomplete from memory — a fabricated sha tail cost a whole approval round). Digest + base both come from the same `show` call." and brain turn contract "every identifier you use must come from the context."

## 7. Quota awareness — GitHub and provider quota are pipeline infrastructure

Mission delivery, auto-merge, and redelivery share GitHub API capacity with operator observations. Never use `--watch`; allow at least 60 seconds between observation polls. Use Git fetch when updating local refs, and prefer bounded one-shot `gh api` observations over repeated GraphQL-backed `gh pr view` polling. Check `gh api rate_limit` when delivery reports `gh.command_failed`; do not assume every failure is quota exhaustion. This is not permission to push to main: use the existing operator landing path in `AGENTS.md`. Respect per-engine slot caps, avoid hammering an unavailable provider, and report observed quota signals.

Source: agentos-babysit — "GitHub API quota is pipeline infrastructure (2026-07-21)" and engine facts (grok `Cancelled`, claude auth) plus `engine_health` in board sense.

## 8. Derived work cites observed evidence

Each derived Idea must name exactly one `evidence_id` from the board's `derivable_evidence` and state the fix, the file, and the regression test. Never restate a passed check as a defect. When `derived_budget.remaining` is 0, the Brain reports and waits.

Source: corpus/notes/2026-09-03-zero-touch-brain-run.md — "Observed on the delivered tool": "A hyphenated query without quotes fails on FTS5 syntax (`zero-touch` reads as a column filter); quoting works. Candidate for the next idea."
