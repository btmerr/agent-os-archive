# Astra autonomy trial results

Status: partial, trials stopped by Brian on September 5. The two direct
attempts are complete. Neither Agent OS attempt, the concurrent-delivery trial,
nor either failure scenario has started. Brian requested completion of the
non-trial work only. Do not start further trials without fresh authorization.
This is not evidence that either harness performs better.

## Non-trial closeout, September 5

Both merged product commands were rechecked against a snapshot of the live
graph for Mission 01M1MQVPTDVM61X5N1AT44SPG3. Cost reports 20,764 planning tokens,
185,892 execution tokens, unknown review tokens, and unknown prices in every
phase. Timeline reports MERGED, 642.568 wall seconds, 384.988 active-union
seconds, 60.720 planning seconds, 196.860 unknown seconds, and zero retries.
Zero recorded capacity-wait seconds does not prove there was no capacity wait.

Commands (neither starts a Mission):

```sh
python3 -B tools/mission_cost.py 01M1MQVPTDVM61X5N1AT44SPG3 --json
python3 -B tools/mission_timeline.py 01M1MQVPTDVM61X5N1AT44SPG3 --graph /Users/owner/.local/state/agent-os-v1/graph.sqlite3 --json
```

Actionable conclusions supported now:

- The report tools expose missing accounting and unexplained time without
  inventing a cause or dollar total. Use source lineage before proposing repair.
- The frozen physical-sidecar requirement induced avoidable database code.
  Product integration uses the existing supported snapshot reader instead.
- Two direct fixture passes do not establish Agent OS autonomy, superiority,
  concurrent delivery, or safe failure recovery. Those measurements are absent.
- Claude confirms acceptance stages 1–2 and the redundant-start repair are
  unstarted and retained in its lane. No completion claim covers those items.

The separately repaired product CLIs merged in PR #883 as
cbf5f1c0c1eb624cb402e3c4db31bb6ab9e3c856. Frozen initial-trial candidates remain
unchanged. Earlier "unmerged" descriptions below identify the state when each
observation was made, not the current landing status.

## Initial observations

| Task | Harness | Seconds | Independent frozen acceptance | Rescue / rerun |
| --- | --- | ---: | --- | --- |
| Timeline | Direct Codex CLI | 206.516 | 5/5 passed | 0 / 0 |
| Cost | Direct Codex CLI | 370.236 | 3/3 passed | 0 / 0 |
| Timeline | Agent OS | Not started | Not measured | Not applicable |
| Cost | Agent OS | Not started | Not measured | Not applicable |

Both direct attempts used gpt-6-astra, high reasoning, Codex CLI 0.153.4,
workspace-write containment, network disabled, no user rules, no multi-agent
tools, and source seed 718e7892bf0cd35ff822b12e19a538eaca367034.
They overlapped and shared the host with a release gate. Durations are observed
wall time, not isolated model-speed measurements. Operator minutes were not
timed and remain unknown. Provider cost was not reported and remains unknown.

| Task | Reported input tokens | Cached input tokens | Output tokens |
| --- | ---: | ---: | ---: |
| Timeline | 211373 | 174720 | 6147 |
| Cost | 582683 | 532352 | 10153 |

Cached input is a reported component, not an additional token total. Neither
these counters nor successful fixtures establish all-in dollar cost.

Root ran the frozen acceptance tests independently after each process exited
zero. Both acceptance-file hashes still match their frozen hashes. Each
candidate added only its permitted CLI and focused test file. Existing files
and frozen tests were unchanged. Passing fixtures do not prove full correctness
or production suitability. No candidate is merged.

## Actionable finding: our read-only requirement creates avoidable complexity

The cost fixture keeps a SQLite writer open and requires every database
sidecar byte to stay unchanged. A disposable reproduction using SQLite's own
mode=ro connection and PRAGMA query_only=ON returned integrity=ok but changed
graph.sqlite3-shm. Read coordination is not a durable graph mutation.

The cost candidate added a custom WAL checksum/replay implementation and
initialized Graph's private fields to pass this contract. This is a material
maintenance risk, despite passing all three acceptance tests. The timeline
candidate reused Graph.open_readonly and explicitly refuses nonempty WAL.

Recommendation for the eventual product: use supported SQLite snapshot/read
mechanisms, protect durable graph contents, and permit necessary read-lock
coordination. Do not ship a custom database-format parser just to satisfy our
overly strict fixture. Preserve the frozen initial attempts; label any later
contract correction and repair as a protocol amendment/operator intervention.
Do not attribute this induced complexity solely to the model or harness.

The existing agentos/report_graph.py already supplies the needed implementation:
open_report_graph(path, explicit=False) uses SQLite's backup API and then
Graph.open_readonly. A separate disposable proof passed the direct candidate's
pure cost projection this handle while the source writer remained open. It
reported the expected $1.25, preserved the source's complete logical SQL dump,
and rejected a write through the report handle with graph.read_only. Neither
frozen candidate nor acceptance test was changed. Use this existing helper for
the eventual integration, rather than adding another graph-opening abstraction.

Operator integration is now prepared, unmerged, in the Codex worktree's
tools/mission_cost.py and tools/mission_timeline.py. This is not a fifth model
attempt or a revision of either frozen candidate. It replaces only input
opening with open_report_graph and preserves the candidate projections.
tests/test_mission_reports.py passes two focused checks covering both CLIs:
committed live WAL input, logical source preservation, honest missing timing
and prices, and absent/corrupt database rejection without initialization.

Running the frozen timeline suite against this separate integration gave four
sidecar-preservation failures: ordinary SQLite created coordination sidecars
even on a closed WAL-mode database. The original candidate still passes the
original suite. Do not present the integration as meeting the frozen physical
byte contract. Before landing, the product tests need an explicit logical-data
preservation contract, with the initial comparison retained separately.

Product protocol amendment (not applied to initial trials): the worktree now
has tests/test_mission_cost.py and tests/test_mission_timeline.py derived from
the frozen checks, replacing physical-sidecar hashes with complete logical
SQLite dumps. All behavioral assertions remain. Together with the live-WAL
integration cases, all ten tests pass. The untracked acceptance copies were
removed only from this integration worktree; originals remain in all trial
checkouts and frozen/ with their original SHA-256 values. Native attempts must
still use those originals. No initial trial outcome has been rescored.

## Real-graph observation from the unmerged product CLIs

At 2026-09-05T21:04:14Z, both CLIs read the 367 MB live graph using temporary
read-only snapshots. Mission 01M1MQVPTDVM61X5N1AT44SPG3 was MERGED:

- Wall span: 642.568 seconds; planning: 60.720 seconds.
- Execution: 197.440 seconds; verification: 34.715 seconds.
- Review: 139.603 seconds; delivery: 13.230 seconds.
- Unattributed gaps: 196.860 seconds; largest gap before execution: 182.661.
- No recorded retry. Active union and sum both equal 384.988 seconds.
- Recorded tokens: planning 20,764; execution 185,892; review unknown.
- Dollar cost: unknown for all phases, not zero.

Actionable interpretation: coding occupied less than a third of this mission's
observed wall span. The largest opportunities to investigate are the
unattributed pre-execution delay and review latency. The graph does not establish
the cause of that delay, so it is not labeled engine-capacity wait. Missing
price receipts currently prevent a defensible all-in dollar comparison.
This demonstrates useful local CLI output, not deployment or complete trials.

## Evidence

Private trial root:
/Users/owner/.local/state/agent-os-v1/analytics/astra-trials-WvIHay

- frozen/: original specs, common prompt, tests, native submission bodies.
- cost-direct-evidence/attempt.json and stdout.jsonl: timestamps, exact argv,
  model selection, terminal output and usage.
- timeline-direct-evidence/attempt.json and stdout.jsonl: equivalent timeline
  records.
- cost-direct/ and timeline-direct/: untouched candidate outputs for comparison.

Remaining: both native attempts, four-attempt comparison, chosen report
integration, parallel delivery, isolated unavailable-dependency and denied-action
trials, live metric verification, and Claude's retained acceptance stages 1–2.
