---
title: Co-failure-aware model teams
source: 2026-08-25 multi-model harness research
fetched: 2026-08-25
topics: multi-model, routing, ensemble, calibration
kind: research
corpus_status: current
---

# Co-failure-aware model teams

Status: **dormant and not queued**

## Outcome

Measure which engines and reviewers fail on the same exact cases before Agent
OS spends money on a second model. Build a calibration matrix over frozen
execution and review cases. For each candidate team, report:

- individual success and failure counts;
- the observed all-members-wrong rate with finite-sample bounds;
- the second member's incremental catches after the first member fails;
- false blocks, ambiguous results, cost, latency, and missing coverage;
- results split by mission class, risk tier, and proof type.

Use this evidence to propose, in shadow mode, whether a second generator,
verifier, or reviewer has positive expected value for a task class. Provider
or model-family difference is not evidence of useful diversity by itself.

## Boundaries

- No majority vote becomes approval, verification, or release authority.
- Exact executable gates and the existing binding review semantics remain the
  completion authority.
- Do not infer co-failure from different tasks or unmatched case versions.
- Unknown, missing, or unpriced outcomes stay outside the known denominator.
- Do not train a team selector until the frozen corpus has enough joint
  failures to bound the possible gain.
- Retire any team whose incremental catch is smaller than its false-block and
  cost burden on held-out cases.

## Adjacent queued work

This consumes the canonical usage envelope
`01M0XM6WYZBMQ85VNG335Q7N35`, current reviewer calibration work, routing
ledger work, and long-horizon benchmark. It complements the queued
cheap-generates/verifier-checks tier `01M0B8MKPJTPK10HAXX2NBR89X`; it does
not create another live ensemble path.

Primary evidence:
[When Does Combining Language Models Help?](https://arxiv.org/abs/2606.27288).

## Evidence update 2026-09-11

Measured co-failure in generated code: 3- and 5-version ensembles realize
0.43 and 0.44 of the reliability gain expected under independence;
same-model ensembles fall below 0.3 (arXiv:2607.02808, 2026-07-02, Grok
discovery). Generative-process diversity and correlated failure are
negatively associated across 38 models (arXiv:2609.03422, 2026-09-03). The
all-wrong rate, not vendor count, remains the quantity to measure.
