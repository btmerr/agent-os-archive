---
title: Batch 004 medium modules A source-purpose review
source: repo
fetched: 2026-11-08
kind: research
corpus_status: current
applies: planning, review
---

# Scope and result

Read all 30 assigned sources in full: 5,122 lines. The source baseline is
`c3a1b397fdec4bffc47e7918be4fee9d83a436f7`.
The companion catalog accepts 29 primary-purpose records covering 4,872 lines.
One 250-line module remains pending because its canonical declaration omits a
material process-control responsibility. Zero assigned files remain unread.

Accepted means the declared primary purpose matches the inspected source role.
It does not mean every branch is correct. Two concrete behavior findings below
remain attached to accepted purpose records as explicit limitations.
No canonical purpose, owner or proof reference was rewritten. The catalog
resolves them through `meaning_source: architecture_modules` and adds specific
roles, lifecycles, relationships, source symbols and hashes.

Review started at 2026-11-08 21:51:38 UTC. Complete-source review, selected
caller/test reading, catalog authoring and the optional-reader check finished
at 2026-11-08 21:55:13 UTC: 215 seconds (3 minutes 35 seconds). That interval
excludes this final review note and coordinator integration. The eight-minute
bound did not require leaving a source unread. Artifact writing completed at
2026-11-08 21:55:47 UTC, 249 seconds (4 minutes 9 seconds) after the start.

# Findings

## A01: Heap-report declaration omits process termination

Deferred path: `agentos/heap_report.py`.

The canonical purpose describes threshold-triggered tracemalloc reporting and
post-startup garbage-collector posture. `HeapMonitor.tick` also invokes
`_exit_if_over_ceiling` before normal report-threshold handling. That helper
reads `storage.heap_exit_mb` or the supplied exit ceiling, attempts a report,
and calls `self.exiter(3)`. The default exiter is `os._exit`. It exits even if
tracing or report writing fails.

Selected existing test source explicitly asserts that termination behavior,
including the reporting-failure case. Those tests were read, not run.
This is a material operating responsibility missing from the declaration,
not evidence of an unintended implementation. The remaining task is to
reconcile the canonical purpose with reporting, GC posture and configured
memory-ceiling termination. The module is absent from the accepted catalog.

## A02: An approval-presence rule does not prove approval preceded execution

Accepted purpose path with a behavior limitation: `agentos/control_evidence.py`.

`approved_before_run` returns success when a pack has a Run and the recorded
Answer's choice is `approve`. It does not compare approval/run timestamps or
require a matching mission/run digest. Its docstring says the Answer is for
the Build's digest, and the rule name states temporal ordering. The selected
existing `pack` fixture omits both timestamps and binding digests, and the
existing evidence test accepts it.

This source evidence supports a narrow finding: this rule establishes an
approval record's presence, not the ordering/binding implied by its label.
The module's primary role as a control-to-evidence reporter is substantiated,
so its record remains accepted with that limit. A separate correction or
focused behavioral proof is needed before treating the rule as stronger
approval-before-execution evidence. No runtime result was reproduced here.

## A03: A held tool call alone is absent from the suggested next action

Accepted purpose path with a behavior limitation: `agentos/handoff_summary.py`.

`summary` receives `held_calls` from `_tool_calls` and includes them in the
held list. It calls `_next_action(doubted, decisions)` without those calls.
When both arguments are empty, `_next_action` returns `kind: none` and
"Nothing is waiting." A nonexpired held tool call can therefore appear in
the held list beside that contradictory next-action text.

The complete inspected `tool_interrupts.hold` definition writes the held
Event and does not create a Decision, so a separate held Decision is not
intrinsic to that state. The selected existing handoff test combines open
tool calls with Decisions and checks that a Decision is suggested first.
It does not establish the tool-only case.

The module still implements its declared handoff projection, so its purpose
record is accepted with this exact limit. No fix or new test was added.

# Reviewed finding evidence

- `agentos/heap_report.py`: `774be32330d689ac3d38e58838eb07f059d4aab6b4dafef3fa531ace93c26bc9`
- `tests/test_heap_report.py`: `aaff0d2b435953feae95c535235d2dd91ba46b5858b4383e8d741d714c123cf3`
- `agentos/control_evidence.py`: `cb14ad23a8608ee0b1dae9b77a8d8bd46abc1431c609631bab68c90e52834ac0`
- `tests/test_control_evidence.py`: `cb28c152f4edcbf8843ad57d4b9db2102954f32e05402a62b22c4aa1daaf4f17`
- `agentos/handoff_summary.py`: `0c1cbe59adb0083953397729afc77ef889659b667defcc89844ad176abacdc92`
- `agentos/tool_interrupts.py`: `1a60e6667e6bdb380b5227ab5fc3ff0dd641f32b83c23e61a72c274c5032e899`
- `tests/test_handoff_summary.py`: `7456a8a3f467b7a1ec4a32d2aff864a23df615c55f221bb72a2d1b4f79f47b39`

# Validation and limits

The existing optional reader was invoked with:

```sh
python3 tools/file_purpose.py --catalog corpus/research/repo-audit-pilot/batches/004-medium-modules-a.json --check --json
```

Its actual command exit status was zero. The result contained 29 `current`
records and zero catalog diagnostics. This confirms source, canonical meaning
and evidence bindings. It does not prove runtime behavior or semantic completeness.

Caller/test excerpts were read only where needed: external-candidate binding,
native landing authority, graph-mart incremental invocation, the three findings,
and Idea requirement settlement. Their relevant symbols and complete-file
hashes are retained where used. Extra excerpts do not count as completed
reviews of those other files. Imports visible in a reviewed source establish
a direct dependency, not review of the whole dependency implementation.

Other record limits preserve distinctions between durable admission and merge,
pure authorization snapshots and effect dispatch, in-memory invitations and
durable one-use enforcement, citation shape and factual truth, and bounded
per-page reads versus complete collections.

No tests, model turns, browser observations, provider actions or live storage
operations were run. Only this shard's two audit artifacts were written.
No source, prior batch, inventory or governance file was changed. No commit
was made. These artifacts remain optional assistance and introduce no gate.
