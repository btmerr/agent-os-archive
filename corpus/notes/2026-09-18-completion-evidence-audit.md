# Completion evidence audit — 2026-09-18

Audited live build: `6f8269a601f65460eafaa5b5350c50f3b442fed0`.

## Result

Of the fixed 20-build cohort, 13 have complete recorded criterion evidence and seven lack evidence for 17 required criteria. Every criterion in this cohort is classified as review-required by its recorded coverage mapping. These counts describe evidence support, not a fresh execution or independent correctness judgment of every historical repair.

Two of the 13 lack a recorded deployment receipt. Both merge commits are ancestors of the audited live commit; the audit confirms their code is present now, but does not invent or backdate missing historical receipts.

Seven builds had a concrete presentation discrepancy: the intent trace disclosed missing criteria while the Build risk section said no unresolved issue was recorded. Work detail also used an unqualified finished sentence. The no-change case claimed the whole requested outcome already held even though its criterion proof was missing.

## Selection and coverage

The cohort is the first 20 canonical MERGED or ALREADY_SATISFIED records in the current paginated mission listing, ordered by updated time. Selection was saved before reading outcome details. The listing contained 1,020 records and 442 finished records.

Inspection of file scopes showed that the original 20 did not include a UI-source change. Rather than alter the cohort after seeing results, one deterministic supplemental case was added: the most recently updated finished mission permitting a web/iOS source path, with an observed web change confirmed in its manifest. Original counts remain 13/20 and 7/20.

Coverage includes documentation, code, a no-change settlement, and recovered/retried work. Build and Work HTTP responses and immutable source artifacts were collected for every cohort member. All 22 directly linked Memory records and 31 notification receipts were inspected. Ten cohort builds appear on the current 100-row Library page; older linked Memory records were checked from their source artifacts. No accepted visuals appeared in that Library response, so this audit does not claim a real visual-gallery example.

## Per-build evidence

Finished below is a lifecycle fact: 19 MERGED and one ALREADY_SATISFIED. It does not mean all requirements have been proven.

| Build | Criterion evidence | Missing criteria | Deployment receipt |
|---|---|---:|---|
| [Document named execution-host selection for owner-authored Agent API specs](https://jammy.example.ts.net/work#/builds/01M2Q8GM843M7DNGRQBMX7TASE) | Complete (review-supported) | 0 | confirmed |
| [Document the native PostgreSQL catalog prerequisite for a remote Agent OS host](https://jammy.example.ts.net/work#/builds/01M2Q6E1AMNVRG7VF3M8TV79PC) | Complete (review-supported) | 0 | confirmed |
| [Make recovery from RECOMPOSE_BLOCKED callable, safe, and consistent across existing clients.](https://jammy.example.ts.net/work#/builds/01M2P4G8DVPW704JE7N5093TWE) | Complete (review-supported) | 0 | not_recorded |
| [Complete failed Idea settlement without breaking existing retirement and planning flows.](https://jammy.example.ts.net/work#/builds/01M2NPZ8AVTT04Y9MR8N9C2VT7) | Complete (review-supported) | 0 | not_recorded |
| [Task C: the criteria-confirmation pass must cite evidence per criterion](https://jammy.example.ts.net/work#/builds/01M2GQYSTHHZH15PRBKAVHZ7SC) | Complete (review-supported) | 0 | confirmed |
| [Route low-risk docs-only missions to the OpenCode executor](https://jammy.example.ts.net/work#/builds/01M2K9TTY9YSBQG5ZF066TYRMX) | Complete (review-supported) | 0 | confirmed |
| [Task D: the Brain must re-check Dependencies mechanically every turn](https://jammy.example.ts.net/work#/builds/01M2GAH5YR1Q36HSTF66MRCN2F) | Complete (review-supported) | 0 | confirmed |
| [Task B: give the executor a per-run scratch Agent OS state root](https://jammy.example.ts.net/work#/builds/01M2GPGVF5HCQBYKB8ND6TE67J) | Complete (review-supported) | 0 | confirmed |
| [Task A: let the Brain's gate projection read a red verdict's diagnostics sidecar](https://jammy.example.ts.net/work#/builds/01M2GAND7HDM8XNGMT13T9V1Z6) | Complete (review-supported) | 0 | confirmed |
| [Bound the repository-index cache with a byte ceiling and least-recently-used eviction](https://jammy.example.ts.net/work#/builds/01M2BT61S2EQJZD8Z4Q9QQXPYW) | Complete (review-supported) | 0 | confirmed |
| [Explain candidate deployment latency and expose repeated Brain test collection.](https://jammy.example.ts.net/work#/builds/01M24VVZ4BAPD2FFJECA32ZS0K) | Complete (review-supported) | 0 | confirmed |
| [Explain how Brian can define, authorize, and audit a standing Goal.](https://jammy.example.ts.net/work#/builds/01M1VVNEBH25FMN3RRD9N7XF4G) | Incomplete | 1 | confirmed |
| [Let canary version 2 pass a fully delegated five-Idea cohort after Brian ratifies its outcomes.](https://jammy.example.ts.net/work#/builds/01M1VRYGCZQEW3YK82VNDYT3FW) | Incomplete | 7 | not_applicable |
| [Deliver Brain doctrine lesson 8 with proof in the supported verification environments.](https://jammy.example.ts.net/work#/builds/01M1VRRB12DBJ0QFEMRNCEFPWE) | Incomplete | 3 | confirmed |
| [Let Brian ratify delegated outcomes at Goal completion, with one trust credit per eligible action class per Goal.](https://jammy.example.ts.net/work#/builds/01M1TW6CGK2F9VAGFSBDA7AWFP) | Complete (review-supported) | 0 | confirmed |
| [Show and audit every derived Idea under a delegated Goal.](https://jammy.example.ts.net/work#/builds/01M1TRTGA8TKG20Q7SYPNNK50W) | Incomplete | 2 | confirmed |
| [Let Brian approve retirement of exact obsolete live probes while preserving their recorded evidence.](https://jammy.example.ts.net/work#/builds/01M1TNS1A7G9A2VRH91W2WT9ZM) | Incomplete | 1 | confirmed |
| [Let the Brain queue evidence-bound Ideas within an approved Goal budget and ask Brian once when that budget is spent.](https://jammy.example.ts.net/work#/builds/01M1TNHFGK2TPABTVEK6ANS6YQ) | Incomplete | 1 | confirmed |
| [Authorize evidence-bound Ideas within the owner's Goal budget and audit each delegated creation.](https://jammy.example.ts.net/work#/builds/01M1TGV0D42TE2N7V0Z0PB3X47) | Incomplete | 2 | confirmed |
| [Show the age of the oldest merged Mission counted as unobserved in scoreboard JSON.](https://jammy.example.ts.net/work#/builds/01M1T7RTRMTFSHHCM0GA2KJN71) | Complete (review-supported) | 0 | confirmed |

## Supplemental UI case

[Show graph-measured spec-shape outcomes on pending approval cards without changing existing card literals or approval authority.](https://jammy.example.ts.net/work#/builds/01M1FJXX78421JWJRD1EXF0KMX) changed `agentos/web/app.js`. Its certificate lacks two required criterion observations. It reproduces the same misleading all-clear, and uses the same repair. It is excluded from the primary 20-build counts.

## What changed

- Build risk and Work/Build detail consume the canonical criterion gaps. A missing review is no longer presented as an all-clear. Lifecycle states are preserved.
- The no-change result is described as a recorded settlement, with incomplete evidence disclosed, rather than a blanket verified-outcome claim.
- Verification claims and Library proof levels use the same candidate binding as the completion certificate. A controlled PostgreSQL regression exposed old passing verification being attributed to a newer candidate; this was not observed in the live 20-case cohort.
- Finished builds with missing criterion evidence or a missing deployment receipt offer **Create verification follow-up**. It creates a Work note naming the original Build, candidate, missing criteria and proof types, or the deployment check needed. Nine cohort builds qualify. Planning and approval use existing flows. It does not execute or rewrite old proof. Browser/device proof remains distinct from automated tests and review.

## Notifications and Library

The inspected notification receipts describe DRAFT_READY, failure, recovery, or interrupted workflow effects at their original transition. They do not claim criterion completion. Native pending-notification selection checks current mission state before delivery; historical failure receipts are not rewritten when work later succeeds. No notification wording/policy change is warranted by this cohort.

Linked merge Memories record merge provenance, not criterion completion. The two missing deployment receipts stay explicitly missing in product proof levels. Library stale-verification behavior is covered by the controlled candidate-change regression above.

## Remaining evidence gaps

The seven historical builds and supplemental UI case retain their missing proof. A later verification follow-up must bind observations to the revision it actually checks. Human confirmation does not substitute for independent review or device/browser observation. The audit never marks unobserved historical criteria passed.

## Verification and reproduction

Native PostgreSQL regression coverage lives in `tests/test_intent_trace_native.py`. The new cases check misleading risk summaries, Work/Build agreement, no-change wording, candidate-bound Library claims, read-only follow-up preparation, and real Work creation without starting/revising a Mission.

The shared disposable PostgreSQL UI fixture is `python -B -m tests.intent_trace_fixture`. `IntentTraceUITests` exercises a failed creation, retry, saved follow-up, and navigation to the new Work note on iPhone and iPad simulators. Physical-device installation remains a separate prerequisite tracked in btmerr/jamburgr#726.

Full retained evidence: `/Users/owner/.local/state/agent-os-v1/verification-evidence/hard-caps-redesign-20260916/completion-audit/`. The cohort, source receipts, Build/Work responses, Library response, deployment ancestry results, supplemental case, and screenshots are preserved there. Final live verification is recorded in that directory after the release gate.
