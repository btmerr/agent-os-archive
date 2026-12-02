---
title: Session log analysis tools and a local Agent OS pilot
source: repo; local bounded transcript sample; linked primary tool documentation
fetched: 2026-11-07
reverify: 30
topics: session logs, recurring errors, false positives, tool evaluation, failure prevention
kind: research
corpus_status: current
applies: planning, failure_recovery, review
paths: tools/rule_firings.py, agentos/rule_registry.py, agentos/flight_recorder.py
---

# Session log analysis tools and a local Agent OS pilot

Use Inspect Scout for targeted transcript analysis and local SQL for factual
counts. Begin with read-only findings, validate them against complete episodes
and actual outcomes, and use confirmed failures to choose the smallest useful
repair. New blocking checks must demonstrate fewer failures and less rework
without rejecting work that currently succeeds.

Brian explicitly raised the risk that additional safety machinery could undo
recent progress in reliability. This study tested the first analysis step;
it did not introduce a production gate, hook, service, or autonomous repair.

## Tools evaluated

| Tool | Fit for this work | Evidence and present decision |
| --- | --- | --- |
| Inspect Scout | Pattern and model-based transcript scanners, source references, custom detectors, and validation sets. Supports complex transcripts and importing several trace formats. | Installed version 0.6.2 in a private disposable virtual environment. Exercised offline scanners and source references on the local sample. Recommended first tool for deep analysis; semantic model-scanner accuracy remains to be evaluated. [Scout documentation](https://meridianlabs-ai.github.io/inspect_scout/), [validation](https://meridianlabs-ai.github.io/inspect_scout/validation.html). |
| DuckDB plus existing Agent OS counters | Fast local queries over normalized events; joins to requirements, builds, checks, and repair outcomes. | DuckDB 1.5.6 queried the local JSONL sample. Existing `tools/rule_firings.py` already distinguishes some real rule firings from mentions and passed checks. Its four fixture tests passed. Reuse these instead of building a new analytics service. |
| Tuneloop | Local coding-agent history, tool errors, steering, Git/PR attribution, and optional recurring-theme analysis. | Documentation reviewed, not run. A useful comparator for ingestion and basic accounting. Defaults enable enrichment and detectors, and exported provider keys can be used automatically; select an explicit static configuration for a local comparison. [Project documentation](https://github.com/tuneloop/tuneloop), [default configuration](https://github.com/tuneloop/tuneloop/blob/main/config.json). |
| Phoenix and coding-harness-tracing | Structured coding-agent capture, trace inspection, evaluation, and self-hosted storage. | Documentation reviewed, not installed. Candidate if future capture or a shared trace UI is needed. Historical import and multi-agent identity still require validation. [Coding-agent tracing](https://arize.com/blog/open-source-coding-agent-tracing/), [self-hosting](https://arize.com/docs/phoenix/self-hosting/deploying-phoenix). |
| Langfuse | Session grouping, trace evaluation, datasets, and experiments. | Documentation reviewed, not deployed. A broader platform with multiple storage services. It does not inherently know when a conversation is complete, so session evaluation needs explicit completion handling. [Session evaluation](https://langfuse.com/resources/engineering/evaluating-sessions-conversations), [deployment architecture](https://langfuse.com/self-hosting). |
| Braintrust Patterns and LangSmith Insights | Cross-trace discovery of recurring behavior and failure modes. | Documentation reviewed only. Potential comparison tools if managed analysis is later chosen. LangSmith's external-history workflow uploads those histories into a project. Neither was connected to private logs in this trial. [Patterns](https://www.braintrust.dev/blog/patterns-topics-loop-faq), [Insights](https://docs.langchain.com/langsmith/insights). |

The prior [session-analyzer research](2026-10-28-agent-session-analyzer.md) and
[friction audit](2026-10-14-claude-session-friction-audit.md) were useful starting
points. Their historical counts and proposed product architecture are not
current results. This is an internal diagnostic trial, not a revival of the
previous commercial analyzer build plan.

## What actually ran

The private artifact directory is:

`/Users/owner/.codex/artifacts/session-analysis-pilot-20261107-kd97ioyo/`

It contains `extract_pilot.py`, `scan_pilot.py`, source-prefix hashes and bounds
in `manifest.json`, private normalized events, `scout-results.json`,
`reviewed-findings.json`, and `portable-timeout-controls.json`.

The source window is November 4, 2026 00:00 UTC through November 7, 2026
20:09:23 UTC. Five selected local files were read to captured byte boundaries,
totalling 518,936,036 bytes. Only two sessions contributed records within this
window, and one long Claude operator session dominates the sample. This is a
purposeful sample, not a measure of all agents or the whole production fleet.

The importer reused the earlier audit's bounded-prefix method and the existing
secret-pattern redactor. It kept explicit message IDs, tool IDs, source lines,
timestamps, and captured-source hashes. It excluded API-request copies,
thinking blocks, injected nonhuman text, and compaction summaries from the
human-request count. Human provenance required an explicit human origin marker.
The sources were not modified. Raw transcripts were not committed or uploaded.

| Observation | Result |
| --- | ---: |
| Normalized records | 7,849 |
| Tool results | 6,070 |
| Assistant text records | 1,701 |
| Explicit human text records | 78 |
| Tool results with an error envelope | 60 |
| Additional results reporting a nonzero code in their text | 46 |
| Results reporting a zero code | 123 |
| Results with neither of those failure signals | 5,841 |
| Results containing broad error/failure/blocking keywords | 1,694 |
| Malformed or partial lines in captured source prefixes | 0 |
| Duplicate normalized records in the selected window | 0 |

An output-reported code can describe a nested command or a historical log being
read. An error envelope can represent a correct refusal or a search with no
matches. None of these counts is a count of product defects, failed Builds,
root causes, or wasted operator hours. Missing failure flags do not establish
success either. The Codex adapter does not yet extract all nested execution
results from code-mode tool output.

The corrected bounded extraction took 2.603 seconds. The installed Scout
pattern scanners processed the normalized tool results in 0.573 seconds,
excluding installation, first import, normalization, and interpretation.
Network-connect attempts were explicitly rejected during the scan; the
recorded count was zero. No model-based scanner ran in this test.

### Tests and controls

- **12 of 12 evidence-handling controls passed.** They cover expected negative
  tests, quoted documentation, a successful recovery mentioning earlier failure,
  a search with no matches, actual tool errors, a proper permission refusal,
  historical failure output, warnings, absent exit evidence, and termination.
- **Four existing rule-counter tests passed** through `tools/operator.py prove`.
  These cover real firing/override attribution, passed checks, mere mentions,
  missing codes, ordering, and query construction. The real child exit was zero.
- **Two portable-timeout controls passed.** A valid disposable command completed;
  a deliberately sleeping disposable child timed out after about 0.204 seconds.
  This demonstrates a small alternative to relying on an unavailable utility.

These are useful controls, not a measured field precision or recall score.
The seven contextual findings below were reviewed by the current assistant,
not by a human labeling panel or an independent reviewer. The full catalog and
change-obligation rollout has not been qualified by these tests.

## What contextual inspection found

Private source references below use the long operator session
`86bfad55-fa58-42bc-aa1b-3dff533bdf77`. The manifest maps it to its captured
source. These are historical observations with explicit evidence limits.

| Finding | Evidence | Interpretation and smallest candidate action |
| --- | --- | --- |
| The unavailable `timeout` command was used on two separate days | November 5 and November 7; source lines 157275 and 198480 both contain command-not-found output. A current read-only lookup also found no `timeout` executable. | Confirmed repeated tool-use error. The second episode also tried to read the JSON output that had never been created. Prefer existing operator commands or portable subprocess timeouts and preserve command dependencies. No new repository-wide refusal is needed. |
| A malformed proof invocation constructed `tools.tools/...` module names | Source line 142580 contains the invocation and `ModuleNotFoundError` results. | One invocation-error episode, despite several failing proof names. Use the existing documented command entry point. Do not count each repeated diagnostic as an independent root cause. |
| Mac-only work triggered an unnecessary question | Lines 187599, 187603, and 187616 show the question, Brian's correction, and the operator acknowledging it should not have asked. | Confirmed user correction. Make the already-approved host policy available to the operator. An additional approval requirement would worsen this case. |
| A proof's host assumption caused avoidable late failure | At line 162975 the operator corrected an earlier claim based on Mac results. Line 163271 reports the Linux fixture cause. Commit `bb27619f` changes `tests/test_remote_lifecycle.py` to put the executing interpreter's directory on the fake remote PATH. | The historical fixture cause is corroborated by the repair diff. Preserve that fix and representative host qualification. This is not a claim that the defect remains on current main. |
| Graphmart's scheduler was not maintained through migration | Brian's question at line 197095 is followed by the operator's explanation at line 197189. | Operator-reported history consistent with the earlier source inspection. Reconstruct the exact incident from deployment and job evidence before treating the whole narrative as proven. |
| A seemingly unanswered question was answered later | The follow-up at line 162833 has no adjacent assistant answer. The complete exchange reaches a model-statistics table at line 162975. | A negative control for question analysis. Adjacency and the first excerpt are insufficient; retain the question and follow its full answer episode. |
| A warning may have been deferred too long | At line 197042 the operator described a Build waiting 12 minutes despite an apparently available host and referred to an hour-scale alarm. | Investigation candidate only. Join the Build's events and actual subsequent outcome before calling it a missed warning, a scheduling defect, or a failure to follow policy. |

There were 39 question-like human records. Only one had no assistant text before
the next human message, and contextual inspection refuted interpreting that
adjacency result as an unanswered substantive request. This does not establish
that all 39 questions were answered completely.

## Analysis to build from the logs

### Phrase families and correction language

Brian proposed using phrases such as "I made a mistake" as reliable leads and
mapping common phrase clusters. A follow-up trial used the same frozen sample:
1,701 assistant text records and 78 explicit human text records. It analyzed
those voices separately, normalized apostrophes, and excluded fenced code and
Markdown blockquotes. Tool output was not treated as the assistant's own claim.

The exact phrase "I made a mistake" was absent from this sample. Related forms
identified useful material that generic error-word counts had not isolated.

| Phrase family | Forms observed in the sample | Matching message records |
| --- | --- | ---: |
| Self-correction | "I was wrong", "I misread", "my mistake", "my typo", "my fault", "I should not have", "Correction to something I told you" | 8 |
| Assumption mismatch | "I expected", "I thought" | 2 |
| Rework intent | "I'll rerun", "I'll re-run", "I'll rebuild" | 5 |
| Explicitly unverified state | "not yet confirmed", "not yet verified", "I have not verified" | 8 |
| Human correction | "why are you asking" | 1 |
| Broad workflow term used as a comparison | "correction" | 50 |

These counts overlap. They count messages, not independent defects. One
self-correction message summarizes earlier lessons; seven describe specific
corrections. The assistant reviewed their context, but the claims were not all
independently corroborated against runtime state. Most data comes from one
operator session, so no across-model rate or precision claim is established.

Contextual themes among the specific corrections were:

- **Proof invocation and fixture mistakes:** a missing import in a repair,
  an invalid module name, and zsh failing to split a list of intended proof
  modules. The last admission explicitly says those modules never ran despite
  the other tests passing.
- **Wrong interpretation of evidence:** reporting a Mac proof as evidence for
  Linux behavior, and interpreting delayed approvals as a refusal.
- **Unnecessary intervention:** the mistaken refusal interpretation led to an
  approval loop racing the Brain; a separate message acknowledged an
  unnecessary question about Mac-specific work.
- **Lost continuity:** a replanning admission says a replacement Idea omitted
  remaining follow-ups and their linkage to the brief, leaving nothing queued
  after the first follow-up merged.

For example, source line 182054 contains "I was wrong" and explains that the
operator misread delayed approvals as a refusal. Source line 180268 says
"My mistake again" and describes omitted proof modules. Source line 145982
admits the replanning omission. These are strong leads for reconstructing the
mistake, earlier warning, corrective action, and eventual outcome.

An initial candidate, "my error", also matched "my error-handling idea" at
line 146131. That was a false match and was removed from the admission family.
The refined matcher passed 13 controls covering admissions, ordinary workflow
corrections, a named claim fix, error-handling terminology, negation, uncertainty,
and quoted/code examples. This is a development check, not held-out accuracy.

The local script also mined repeated two-to-five-word sequences and compared
their frequency in correction-bearing messages with the other assistant text.
Candidates included "main fails", "test that fails", and "I stopped". This
association helps discover context and additional phrases; it does not prove
that those phrases identify mistakes. Small support counts produce unstable
scores, and a seed phrase's association with its own selected examples is
circular evidence. Rare explicit admissions remain useful even without a
recurrence count.

Artifacts: `phrase_map.py`, `phrase-map.json`, and `phrase-map-hashes.json` in
the private pilot directory. The script completed in 0.216 seconds. It used
local regular expressions and phrase counts; no model or network call was made.
The families were seeded by the analyst, and the contextual themes above were
reviewed by the assistant. They are not automatically learned root-cause clusters.

Use a hybrid discovery process: seed precise phrases, retrieve their complete
exchanges, discover common variants, and group the surrounding explanations by
what happened. Retain phrase, speaker, negation, quoted status, source reference,
task/Build linkage, corrective action, and verified outcome. Count distinct
incidents separately from mentions or repeated summaries. Use these cues to
prioritize investigation; measure quality from outcomes so candid corrections
remain desirable.

Word-sequence extraction is supported directly by scikit-learn's text
vectorizers. Guided topic modeling can later combine seed groups with embedding
similarity to find paraphrases, if a larger labeled sample shows it helps.
Neither library was added to the Agent OS runtime or exercised in this trial.
[Text vectorization](https://scikit-learn.org/stable/modules/generated/sklearn.feature_extraction.text.TfidfVectorizer.html),
[guided topic modeling](https://maartengr.github.io/BERTopic/dev/getting_started/guided/guided.html).

### Connect findings to the work

Start with factual extraction and reference-backed candidates, then apply
semantic analysis only to selected episodes:

1. **Repeated errors:** group by normalized tool/error signature, then deduplicate
   by session lineage, tool call, Build, and underlying failing operation.
2. **Rework:** connect attempts and superseded Builds to requirements and retained
   artifacts. Distinguish repeated execution from routine polling and valid retries.
3. **Late discovery:** compare when a prerequisite first became observable with
   when it blocked work. Session elapsed time alone is not wasted labor.
4. **Warnings:** link the warning, expected response, actual follow-up, and outcome.
   Retain an unresolved classification when the observation window ends.
5. **Questions and decisions:** identify genuine questions, answer references,
   deferrals, withdrawn requests, and pending work across compaction and handoffs.
   Human requests, generated prompts, and tool results must remain distinct.
6. **Claims and outcomes:** compare claimed completion with commits, proof results,
   deployment identity, and requirement acceptance. Treat narration as a claim.
7. **What works:** retain successful recoveries, correct refusals, and completed
   tasks as controls. A useful change must preserve them.

Scout supports a workflow of building a dataset, inspecting examples, developing
scanners, and validating them against labels. Apply that workflow to each narrow
question, with references and uncertainty retained. Semantic explanations are
investigation leads until supported by the trace and an external outcome or
reproduction. [Scout workflow](https://meridianlabs-ai.github.io/inspect_scout/workflow.html),
[AISI transcript-analysis workflow](https://www.aisi.gov.uk/blog/a-pipeline-for-transcript-analysis-using-inspect-scout).

Logs should become the main diagnostic evidence. They still need joins to the
graph, Git, tests, and runtime observations. A refresh job that silently stops
may produce no failure log. Missing worker history, dropped capture, compacted
messages, and an unfinished active session must be reported as coverage gaps.
Expected activity and independent observations make those absences meaningful.

## Promotion conditions for proposed changes

Run new analyzers and proposed checks in observation mode first. Their failures
must not block existing work. Semantic scanner labels must not become automatic
authorization decisions or new failure verdicts.

Before adopting a new blocking check, demonstrate the specific defect it
prevents, exercise valid counterexamples, replay it against verified successful
work, and compare false refusals, outcome rate, rework, and added latency.
Prefer improving a fixture, command, default, or plan compiler when that solves
the failure without adding a new refusal. Any net increase in unexplained
blocks or failed outcomes stops promotion and triggers revision of the candidate.

The next bounded experiment is a labeled development/hold-out set that includes
these real failures and successful controls, joined to their recorded outcomes.
Compare Scout's contextual scanners with the current workflow and, if useful,
Tuneloop's explicit static configuration. Do not begin by instrumenting every
session, deploying a broad observability platform, or adding new blocking gates.
