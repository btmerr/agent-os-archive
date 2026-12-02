# Graph read-path baseline (data-architecture P0)

**Date:** 2026-07-30 · **Tool:** `tools/bench_graph.py` (bench v1)
**Snapshot:** live graph, 47,079 nodes — 38,984 Events (82.8% of all nodes)

Recorded before-numbers every later storage phase (event diet, derived
read layer) is judged against. Wall-clock on the production Mac, 5 repeats,
SQLite-backup snapshot; workload selection is deterministic (fixed ids and
cursors), durations are not.

| Workload | Cold | Warm median | Warm max |
| --- | ---: | ---: | ---: |
| mission_summary_page (limit 50) | 5324 ms | ~0 ms | ~0 ms |
| mission_show (×3 missions) | 3719–3983 ms | 3670–3932 ms | 4032 ms |
| work_product_list (limit 50) | 1362 ms | 1230 ms | 1324 ms |
| open_decisions | 20 ms | 3.4 ms | 3.9 ms |
| mission_events after midpoint (limit 200) | 4.3 ms | 1.4 ms | 1.5 ms |
| memories_current (limit 50) | 6.3 ms | 3.5 ms | 3.8 ms |
| verify_chain | ~0 ms (single-flight cache; first verification is inside the summary-page cold number) | | |

## Readings

1. **`mission_show` is the operator-facing disaster: ~3.7–4.0 s on every
   call, warm or cold.** Nothing memoizes it. Every cockpit detail view,
   Work build detail, and notification tap pays it. This is the top target
   for the derived read layer (P3) — or for a dedicated summary/detail
   cache with mutation-token invalidation like the summary page already
   has.
2. **`mission_summary_page` cold = 5.3 s** is dominated by first-pass chain
   verification + full-row building; the mutation-token cache then makes it
   free until any write. Under steady mission traffic (writes every few
   seconds) the effective experience trends toward the cold number.
3. **`work_product_list` ~1.3 s per call, no cache** — matches the
   O(all-ideas × graph) finding from the PR #214 review.
4. **Event-driven reads are healthy** (long-poll 1.4 ms warm): the ULID
   cursor path is not the problem. The event *population* is: 82.8% of all
   nodes. The P2 event diet attacks storage/verification mass, not the
   long-poll path.
5. SLO proposal for P3 acceptance: mission_show warm ≤ 150 ms,
   work_product_list warm ≤ 200 ms, summary-page cold ≤ 1 s, no regression
   on the healthy paths. Re-run this tool with `--json` before/after each
   phase and diff.
