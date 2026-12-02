# NOOA paper: recommendations for Agent OS

**Date:** 2026-07-30  
**Source:** [NVIDIA-labs OO Agents: Native Python Object-Oriented Agents](https://arxiv.org/abs/2607.20709)  
**Disposition:** Adopt selected interface patterns; do not adopt NOOA as an
Agent OS runtime.

## Executive recommendation

The paper is relevant to Agent OS primarily as evidence about model-facing
interfaces, not as a replacement architecture.

Agent OS should remain the verified control plane above replaceable coding
harnesses such as Codex, Claude, Grok, Kimi, and Hermes. Replacing that boundary
with an in-process object-oriented agent runtime would duplicate provider
harness behavior and weaken Agent OS's isolation model.

The paper materially increases confidence in three directions Agent OS already
has planned:

1. Make executor completion a structured, validated action.
2. Separate compact model-facing results from complete evidence artifacts.
3. Preserve cache-stable prompt structure and measure context composition.

The most useful new refinement is to validate executor-reported evidence against
the recorded trajectory and filesystem. A structurally valid self-report should
remain a claim, not become proof merely because it conforms to a schema.

## What the paper establishes

### Direct source claims

NOOA represents an agent as a Python object:

- methods are callable actions;
- fields are explicit state;
- docstrings are prompts;
- type annotations are input and output contracts;
- ordinary method bodies perform deterministic work;
- ellipsis-body methods invoke an LLM loop.

Its principal model-facing patterns are typed loop boundaries, live object
references with bounded prompt previews, code as an action language,
programmable loop behavior, explicit state, and model-callable context and
event APIs.

The paper reports:

- 4,309 passes across 4,400 targeted capability-test records;
- 82.2% on SWE-bench Verified with GPT-5.5 at xhigh reasoning, compared with
  78.6% for OpenCode and 78.2% for PI in the reported evaluation;
- approximately 28 calls and 1.1 million tokens per SWE-bench task in that
  configuration, compared with 66 calls and 2.2 million tokens for PI;
- a concentration of remaining failures in batch bookkeeping, recovery,
  refinement, REPL exploration, and decomposition;
- an 11.8-point RHAE improvement from its memory subsystem over Markdown notes
  in one ARC-AGI-3 experiment.

The authors identify premature termination as an important difference between
the evaluated harnesses. NOOA requires a typed completion value containing root
cause, supporting evidence, and a verification command. They report that 77%
of failed OpenCode GPT-5.5 Terminal-Bench trials terminated within ten steps.

### Important limitations

These results do not isolate the effect of any one design choice. Typed
termination, CodeAct, context organization, tool design, live values, and other
harness behavior change together.

The paper is a July 2026 v1 report authored by the framework's creators.
Results are promising design evidence, not independent proof that NOOA's full
architecture transfers to Agent OS.

The memory result is from an interactive-game environment and does not isolate
the effects of keyword retrieval, embeddings, graph activation, consolidation,
or agent-authored importance.

NOOA executes model-written code in the agent process. The paper explicitly
states that its validator protects the loop rather than the host, and that
crossing a sandbox boundary trades away live in-process references.

## Recommendations

### P1: Structured, evidence-aware executor completion

This is the highest-value application to Agent OS.

The current executor prompt asks for a short completion summary. The saved
Codex performance plan already proposes a constrained final response with
criterion-level status and evidence references, implemented for Codex through
`--output-schema`.

Strengthen that proposal with the following contract:

```json
{
  "summary": "short description",
  "criteria": [
    {
      "criterion_index": 0,
      "status": "met | not_met | unknown",
      "evidence": ["bounded artifact, file, or command-event reference"]
    }
  ],
  "verification_attempts": [
    {
      "command": ["argv", "..."],
      "claimed_result": "passed | failed | unknown",
      "evidence": "recorded command-event reference"
    }
  ],
  "incomplete_work": ["bounded description"]
}
```

Require:

- exactly one entry for every approved success criterion, in source order;
- bounded evidence references rather than pasted bulk output;
- explicit `unknown` instead of invented certainty;
- an explicit inventory of incomplete work;
- a provider capability declaration before structured output is requested.

Then validate the response at two levels:

1. **Structural validation:** the provider output conforms to the schema and
   covers every criterion.
2. **Referential validation:** cited files, artifacts, and recorded command
   events exist and belong to the current run.

The second level is the useful addition derived from this review. It lets Agent
OS distinguish:

- a malformed completion;
- a complete but unsupported executor claim;
- a claim whose references resolve to recorded evidence;
- independently verified success.

Append the result as a bounded `run.criteria_attestation` Event. Preserve these
labels:

- `source: executor_claim`;
- `structurally_valid`;
- `references_resolved`;
- `independently_verified: false`.

No executor attestation may:

- upgrade evidence strength;
- substitute for harness verification;
- substitute for independent review where review is required;
- bypass the exact-main deployment gate;
- authorize work outside the approved digest.

Roll out record-only across ten Codex missions before changing delivery
behavior. After the observation period, explicit `not_met`, `unknown`, missing,
duplicated, or malformed criterion coverage may prevent ordinary fast-path
delivery. A positive self-report must never be sufficient by itself to permit
delivery.

**Existing anchor:**  
`corpus/notes/2026-07-30-codex-performance-reliability-plan.md`,
“Structured executor completion coverage.”

### P2: Compact model results bound to complete evidence

NOOA's pass-by-reference result supports an important principle: retaining a
large result should not require repeatedly serializing it into the model
context.

Agent OS should express this at its own boundary without requiring in-process
Python objects:

- the model receives a compact typed result and an opaque evidence handle;
- complete sanitized output remains in the artifact store;
- compact and complete forms share a digest and provenance chain;
- truncation is explicit;
- reviewers and operators can open the complete artifact;
- replay can verify the binding between the compact representation and the
  retained evidence.

This is already captured by queued Idea
`01KY877XKZ36BJAXN59J27EYJ3`, “dual-channel tool and evidence results.” The
paper strengthens its rationale but does not require a new Idea or a change in
graph taxonomy.

### P3: Cache-stable prompt regions and truthful context accounting

The paper separates context into:

1. a stable static prefix;
2. append-only typed events;
3. a dynamic suffix.

This is useful because stable prefixes can be cached while changing state
remains compact and explicit.

Agent OS already has a versioned prompt registry and a content-addressed flight
recorder. It also has queued Context Bill Idea
`01KY877X7HYFT09MWVB8QHK85F`.

The next step should be measurement, not another prompt framework:

- record the digest and size of the role/static prefix;
- record the digest and size of the mission-specific body;
- record injected instructions, skills, memories, and recovery evidence
  separately where provider telemetry permits;
- record cache reads, writes, misses, and unknowns without treating missing
  telemetry as zero;
- compare token and outcome changes before altering prompt ordering.

If measurement shows unnecessary dynamic churn, make the reusable prefix
stable and move per-run values to a bounded suffix. Do not reorganize prompts
solely because the paper's layout is aesthetically appealing.

### P4: A narrow read-only run-context surface, only after continuation

NOOA exposes context blocks and typed event history to the model. The closest
potential Agent OS analogue is a read-only interface through which an executor
can inspect facts already within its authority:

- approved goal and criteria;
- writable paths and exclusions;
- current cumulative size usage;
- prior same-mission failure evidence;
- recent bounded run events;
- artifact handles available to the current run.

This should not expose graph mutation, lifecycle commands, approval operations,
policy changes, unrelated missions, secrets, or additional repository
authority.

Do not build this now. First land and evaluate same-mission Codex continuation.
Continuation may preserve enough provider-managed working context that another
interface would add little value. Introduce a read-only context command only if
recorded recovery traces show that agents repeatedly lose or reconstruct these
facts.

### P5: Test the completion interface at its stress points

The paper's broad capability suite nearly saturates, while multi-step stress
cases separate models and reasoning configurations. Agent OS should apply that
lesson narrowly to the structured-completion rollout.

Fixtures should cover:

- a large list of success criteria with correct indexes;
- one partially met criterion;
- malformed and duplicated criterion entries;
- an executor correcting a schema validation error;
- cited evidence that does not exist;
- evidence belonging to a different run;
- commands claimed but absent from recorded command events;
- bounded output under a large underlying artifact;
- provider output without structured-output support.

These tests belong to the completion contract and adapter boundary. They do not
justify starting a general benchmark platform. The broader Mission Gym remains
behind its existing evidence gate.

### P6: Keep deterministic work outside model judgment

NOOA's separation between ordinary method bodies and agentic methods matches
Agent OS's existing architecture. Continue to keep the following deterministic:

- lifecycle transitions;
- digest and approval validation;
- writable-path enforcement;
- verification receipt validation;
- capability and eligibility derivation;
- completion-schema validation;
- evidence-reference resolution;
- delivery and merge authority.

Models may propose, execute within bounds, explain, and make semantic judgments.
They should not become the enforcement implementation for exact rules.

## Ideas not recommended

### Do not replace provider harnesses with NOOA

Agent OS's value is portable control, authority, verification, provenance, and
recovery across multiple engines. An Agent OS-native NOOA executor would
duplicate mature coding harness behavior and make the control plane responsible
for an inner agent loop it does not need to own.

### Do not execute model-written Python inside Agent OS

Agent OS should preserve its external process and OS containment boundaries.
Live Python references are not worth collapsing the security boundary between
the untrusted executor and the control plane.

### Do not replace graph memory

The NOOA memory experiment does not justify introducing another canonical
store, new graph semantics, automatic pruning, or authority-bearing vector
retrieval.

Treat the result as support for the already planned Memory Firewall, governed
lexical retrieval, shadow evaluation, and evidence-gated adoption. Admit
embeddings only if the planned comparison demonstrates retrieval gain over the
deterministic baseline.

### Do not implement method-level model routing

NOOA can choose strategies and models per Python method because it owns the
inner loop. Agent OS should continue routing planning, execution, and review
roles at the mission boundary. Provider harnesses should own their internal
tool and reasoning loops.

### Do not launch self-rewriting agent optimization

The paper suggests optimization across prompts, methods, tools, retry loops,
and decomposition. Agent OS already has evidence-gated skill-improvement and
Mission Gym ideas. Those remain deliberately deferred until creator-journey
evidence shows that skill quality is a material constraint. This paper alone
does not satisfy that gate.

## Execution order

1. Implement the existing Codex structured-completion proposal.
2. Add record-only structural and referential validation.
3. Evaluate ten real Codex missions and classify failures.
4. Decide whether negative or incomplete attestations should block fast-path
   delivery.
5. Implement one dual-channel evidence seam under the existing queued Idea.
6. Use Context Bill measurements before changing prompt layout.
7. Reconsider a read-only run-context surface only after same-mission
   continuation has operational evidence.

## Success measures

The work is useful only if it improves observed outcomes. Track:

- structurally valid completion rate;
- complete criterion-coverage rate;
- resolved evidence-reference rate;
- unsupported positive claims;
- executor-declared incomplete work later confirmed by the harness;
- fast-path deliveries stopped by a truthful negative attestation;
- escaped defects despite a positive attestation;
- completion payload size;
- total and cached input tokens;
- recovery turns caused by lost mission context;
- completion-schema behavior by provider and model.

Do not use executor attestation agreement as a standalone quality metric.
Compare it with verification, review, delivery, and post-merge outcomes.

## Final disposition

The paper's most valuable contribution to Agent OS is the idea that ending an
agent run should be a typed, inspectable, programmatically validated operation.
Agent OS should adopt that pattern while retaining a stronger evidentiary
boundary than the paper demonstrates.

The remaining useful ideas already align with queued work: dual-channel
evidence, context accounting, governed memory, and evidence-based evaluation.
They should be strengthened by the paper, not duplicated as new architecture.
