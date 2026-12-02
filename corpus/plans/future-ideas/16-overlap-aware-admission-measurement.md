---
title: Overlap-aware admission measurement
source: 2026-09-11 improvement landscape research
fetched: 2026-09-11
topics: admission, landing, merge conflicts, concurrency
kind: research
corpus_status: current
---

# Overlap-aware admission measurement

Status: **dormant and not queued**

## Outcome

Record, for every landing attempt, whether the candidate's touched paths
overlapped another in-flight mission's declared writable paths, and whether
the composition succeeded, conflicted, or raced. Report conflict rate by
overlap class (none, same directory, same file, same hotspot file) over a
fixed window.

If the measured conflict rate for same-file overlap is materially above the
no-overlap rate, propose one bounded change: optimistic admission serializes
missions whose declared writable paths intersect on a file, and says so in
the admission record. Anything more (leases, negotiation, a scheduler) needs
the measurement first.

## Boundaries

- Measurement only until the numbers exist. No scheduler, no file leases, no
  new coordination channel.
- Use declared writable paths from the approved spec, not a model's guess.
- Keep the landing lock as the only mechanical landing coordination.
- Do not delay a mission whose paths do not intersect.

## Adjacent queued work

Optimistic admission and the landing lock exist. The Program dispatcher
`01M0XM6ZJPPKJY2G57QT12R800` is queued. This idea adds a recorded overlap
class and a conflict-rate report; it does not change dispatch.

Primary evidence:
[AI Agent Pull Requests: Merge Conflict Rates](https://arxiv.org/abs/2607.04697)
(41.7% cross-agent versus 19.8% same-agent conflict on concurrent PR pairs)
and the Faros review-latency telemetry in the 2026-09-11 note.
