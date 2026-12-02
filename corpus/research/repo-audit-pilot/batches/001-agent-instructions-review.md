---
title: Batch 001 agent instructions and repository entry points
source: repo
fetched: 2026-11-08
kind: research
corpus_status: current
applies: planning,review
---

# Batch 001: agent instructions and repository entry points

Reviewed source base: `c28ae47b30b70bb59dbbdc4de2c29d5e14b5f2bf`.
The working tree also contains documentation-only commit
`7d93fb7db24b2c606f15191353851599a5ccf617`; its changes do not touch these paths.

The first batch reviews **51 paths: 50 regular files and one intentional
alias**. This shard covers **20 tracked paths: 19 regular files and that Git
symlink**. All assigned text was read in full. Relevant implementation,
callers and test sources were inspected selectively. The catalog reuses
`agentos.file-purpose-pilot.v1` with an alternate `--catalog`; it does not
change the default pilot scope, tool, proof selector or any runtime rule.

`owner` values name inferred functional maintenance domains, not assigned
individuals or a new ownership authority. Proof modules are references only.
No skill instruction was executed, no tests were run, and no provider,
credential, production service, deployment or external vendor source was
queried. The source-backed wording corrections below were applied after review, along
with the optional partial-audit pointer in AGENTS.md. They add no new gates.
A lookup status of `current` only means the recorded bytes match this review;
it is not a general semantic or live-correctness verdict.

## Twenty-path review inventory

| # | Path | Specific purpose | Review disposition |
|---|---|---|---|
| 1 | `.claude/launch.json` | Configure the optional Claude development-server entry named dev-cockpit to launch tools/dev_cockpit.py with port 4747 and automatic port selection. | Development-only stub launcher; external launcher use not exercised. |
| 2 | `.claude/settings.json` | Register a Claude PreToolUse hook for Bash that runs the repository session guard with a ten-second hook timeout. | Narrow Bash hook; not an OS sandbox or universal command policy. |
| 3 | `.claude/skills/agentos-babysit/SKILL.md` | Guide authorized mission submission, approval, observation and recovery through the Agent API/MCP helpers, including interpretation of terminal states and retained-candidate recovery. | Mission-operation role retained; historical landing/quality advice reconciled (F09). |
| 4 | `.claude/skills/agentos-deploy/SKILL.md` | Describe manual and scheduled Mac deployment through the canonical deploy-once driver, its environment and evidence, release proof, startup checks and recovery observations. | Mac deployment procedure; configured fallback claim corrected (F04). |
| 5 | `.claude/skills/agentos-fly-gate/SKILL.md` | Guide configured Fly release-test offload, exact-candidate images, required remote execution or explicit fallback, Machine cleanup/reconciliation, and interpretation of shard evidence. | Current explicit-fallback source contract agrees; no Machine/token/cost observation. |
| 6 | `.claude/skills/agentos-operator-process/SKILL.md` | Provide a short index of optional operator helper commands while delegating scope, authority, proof and completion rules to AGENTS.md. | Small delegated index now explicitly retains the current growth exception (F02). |
| 7 | `.claude/skills/agentos-research-refresh/SKILL.md` | Specify a bounded weekly research-delta workflow: verify primary sources, reconcile existing proposals, update harness digests and a dated research note, and prepare one unmerged PR. | Weekly research authoring differs from daily local index refresh; no active schedule verified. |
| 8 | `.claude/skills/agentos-spec-authoring/SKILL.md` | Guide authoring and reviewing complete mission specifications: scope, proof, guarded paths, execution selection, special move-only work and known failure patterns. | Authoring guidance retained; superseded size, churn and count-pin rules corrected (F01-F03). |
| 9 | `.claude/skills/corpus-search/SKILL.md` | Describe selective corpus retrieval for uncertain decisions, bounded evidence packets, opt-in shadow measurements and corpus health checks while keeping retrieved content separate from authority. | Optional retrieval workflow; search may rebuild an index and shadow writes evidence. |
| 10 | `.claude/skills/ios-liquid-glass-design/SKILL.md` | Summarize version-stamped iOS material, hierarchy, geometry and accessibility guidance, with a historical Agent OS design-direction proposal. | Platform guidance now points to the approved product direction (F06). |
| 11 | `.claude/skills/ios-swiftui-craft/SKILL.md` | Provide version-stamped SwiftUI implementation guidance for Observation, concurrency, native materials, transport, push, performance, accessibility, tests and XcodeGen project setup. | Swift/XcodeGen guidance; current source has Swift 6 and an iOS 18 floor. No native build performed. |
| 12 | `.claude/skills/muse-code/SKILL.md` | Document the Muse CLI adapter operating recipe, harness-owned containment flags, stream/exit interpretation, isolated settings home and explicit model-tier overrides. | Adapter recipe matches source constants; live access, pricing and provider version not checked. |
| 13 | `.claude/skills/notification-design/SKILL.md` | Describe notification semantics, interruption tiers, copy budgets, single-attempt receipts, safe actions and deep-link/parity review expectations. | Semantic guidance retained; channel and implemented hold-down claims corrected (F05). |
| 14 | `.claude/skills/slop-check/SKILL.md` | Guide code-quality review by measuring structural deltas, inspecting localized complexity/duplication findings, and using the existing ratchet baseline and debt-ledger machinery. | Measurement guidance is distinct from enforcement and retains the bounded LOC exception (F02). |
| 15 | `.claude/skills/ui-surface-parity/SKILL.md` | Define current Work/Builds/Library vocabulary, shared state/action semantics and proportional rendered-proof expectations across web, native and push surfaces. | Current proportional parity procedure points to the approved Work/Canvas/Builds authority. |
| 16 | `.gitignore` | Exclude local Python/build caches, virtual environments, macOS metadata, machine-local .agents mirrors and gate log artifacts from normal Git discovery. | Local/build artifact selection, not a security boundary. |
| 17 | `AGENTS.md` | State the repository execution contract for authority, outcome completion, worktree coordination, focused proof, landing, deployment claims and task-specific source references. | Primary contract; optional partial-audit pointer added without a workflow requirement. Link authority reviewed below. |
| 18 | `README.md` | Orient readers to Agent OS product positioning, mission/review flow, role presets, core layout, verification paths and provider-specific acceptance limits. | Primary overview; review-fallback assurance and taxonomy wording corrected (F07-F08). |
| 19 | `pyproject.toml` | Declare Python distribution identity and floor, base and optional dependencies, the agentos console entry point, setuptools package discovery and selected packaged web/preset assets. | Build/install manifest; no package build, dependency resolution or wheel-completeness proof. |
| 20 | `CLAUDE.md` | Preserve the Claude instruction filename as an alias of the single `AGENTS.md` execution contract. | Reviewed link, intentionally outside the regular-file catalog. |

## Intentional instruction link

`git ls-files -s -- CLAUDE.md` records mode **120000** and blob
`47dc3e3d863cfb5727b87d785d09abf9743c0a72`. The Git blob is exactly the nine
bytes `AGENTS.md`, with no newline. The working-tree link has the same relative
target. The link therefore delegates content to the root `AGENTS.md`; it is
not a second instruction document or an unused duplicate.

The target text was read in full as the `AGENTS.md` review. The link-target-byte
SHA256 is `a54ff182c7e8acf56acfd6e4b9c3ff41e2c41a31c9b211b2deb9df75d9a478f9`. Its purpose/lifecycle are an intentional compatibility
alias for Claude-oriented instruction loading; the functional maintenance
domain is repository governance. This states repository intent, not a test of
an external provider's discovery implementation.

`tools/file_purpose.py:106` (`_regular`) explicitly rejects a symlink in any
path component. Relationship and evidence targets must also be inspectable
tracked regular files. Consequently this shard contains **19 regular-file
records**, with no fabricated `CLAUDE.md` regular-file record and no alias
relationship that would make an otherwise valid record stale. No source was
copied to replace the link and the lookup tool was not changed.

## Source-backed corrections applied

Instruction locations below identify the original wording at the pinned base.
The cited implementation/test behavior was inspected before making the bounded
wording corrections. Historical evidence remains explicit; no behavior, routing
or policy implementation changed.

### F01 — obsolete size-amendment threshold

- Instruction: `.claude/skills/agentos-spec-authoring/SKILL.md:73` describes
  a 125%-to-200% band that needs a ceiling-amendment Decision.
- Current authority: `agentos/overseer.py:941` (`assess_envelope`) classifies
  every size overage below 2× as advisory; at 2× it is hard. Source controls
  are `tests/test_mission_envelopes.py:58`, `:294` and `:413`, including
  delivery without a size Decision.
- Applied correction: state the existing fixed 2× stop and advisory
  sub-2× range. Keep writable-path and timeout constraints separate. Remove
  the obsolete permission step; do not introduce a replacement gate.

### F02 — baseline churn and incomplete growth guidance

- Instructions: `.claude/skills/agentos-spec-authoring/SKILL.md:169` requires
  rerecording baselines for reductions. The blanket ceiling-rise wording in
  `.claude/skills/slop-check/SKILL.md:119` and growth sentence in
  `.claude/skills/agentos-operator-process/SKILL.md:19` omit the current LOC
  exception.
- Current authority: `tests/test_structure_ratchet.py:167` explicitly proves
  reductions pass without rerecording; `tools/slopcheck.py:884` says the same.
  `AGENTS.md:85` and `tools/slopcheck.py:658` permit at most 50 added LOC per
  change when both complexity measures remain within their ceilings;
  `ceiling_growth_failures` at `:667` preserves that exception. Complexity
  and clone ceilings still require their existing remedies.
- Applied correction: make reductions independent of baseline churn;
  point to the current small-LOC exception and require authorization only
  outside it. Keep the existing generator/ledger as authority.

### F03 — a fixed module-count pin no longer exists

- Instruction: `.claude/skills/agentos-spec-authoring/SKILL.md:360` tells
  authors to bump a `module_count` pin in the architecture-contract test.
- Current authority: `tests/test_architecture_contract.py:313` checks the map
  against production inventory; `:320` compares the count to `len(inventory)`.
  Its adjacent comment explains why the hard-coded total was removed.
- Applied correction: retain complete module registration and concrete
  field/proof requirements. Remove the nonexistent fixed-count edit and its
  automatic expansion of writable scope. Change a test only when its actual
  contract changes.

### F04 — Fly preparation does not fall back unconditionally

- Instruction: `.claude/skills/agentos-deploy/SKILL.md:314` says any Fly
  preparation failure keeps local shards.
- Current authority: `agentos/deploy.py:1212` (`_fly_gate_fallback`) raises
  `FlyGateUnavailable` unless `AGENTOS_FLY_GATE_ALLOW_LOCAL_FALLBACK` is `1`.
  `tools/deploy_posture.env:13` defaults it to `0`.
  `tests/test_continuous_deploy.py:1074` covers required deferral and explicit
  fallback. The companion `.claude/skills/agentos-fly-gate/SKILL.md:38`
  already describes this distinction.
- Applied correction: distinguish unconfigured/disarmed local execution
  from configured remote-required execution, which defers on preparation
  failure unless the existing explicit fallback setting permits local proof.

### F05 — notification channel and implementation status are stale

- Instructions: `.claude/skills/notification-design/SKILL.md:3` says ntfy is
  current and APNs is future. Its tier table at `:53` and hold-down discussion
  at `:88` retain that older status.
- Current authority: `agentos/attention.py:119` defines APNs priorities;
  `:2122` (`default_channels`) selects APNs when configured and no other
  production channel. Hold-down and fire-time open-decision checks already
  exist; `tests/test_attention.py:465` covers suppression after an answer.
- Applied correction: describe the implemented APNs/hold-down path and
  cite its tests. Keep unimplemented design recommendations labeled as such;
  do not present the whole attention-v2 program as future work or add a new
  notification/approval requirement. No live channel configuration is claimed.

### F06 — retired project directions are presented as unsettled authority

- Instruction: `.claude/skills/ios-liquid-glass-design/SKILL.md:95` proposes
  three A/B/C directions and `:108` leaves the product identity for a new
  design pass.
- Current authority: `docs/design/DESIGN_SYSTEM.md:7` names the approved
  Work/Canvas/Builds direction and `:15` defines authority order.
  `.claude/skills/ui-surface-parity/SKILL.md:120` says to use CURRENT frames
  rather than generate alternate systems.
- Applied correction: retain platform material guidance with its dated
  provenance, but replace the project-specific re-selection section with a
  link to the current design authority. Do not reopen a settled design or use
  private memory as a competing current product source.

### F07 — README overstates different-provider review

- Statements: `README.md:22` and `:69` describe a different-provider gate
  without the supported fallback distinction.
- Current authority: `agentos/service.py:13983` (`_review_transports`) includes
  the run's own eligible provider as a recorded last resort by default;
  high assurance passes `allow_same_vendor=False`. The controls at
  `tests/test_engine_mixer.py:803` and `:821` distinguish those cases.
- Applied correction: accurately describe normal independent-first
  review, recorded fallback, and the stricter high-assurance profile. This
  review does **not** decide whether fallback policy should change; changing
  that behavior is outside this documentation audit.

### F08 — fixed graph taxonomy count is stale

- Statement: `README.md:89` says eleven node types.
- Current authority: `agentos/graph.py:66` declares twelve legacy graph node
  types, including `Memory`; the separate Memory rationale is in that module's
  docstring.
- Applied correction: use the current count or, preferably, point to the
  canonical set instead of maintaining another number. This does not authorize
  any new node type. The README's SQLite file description is true of
  `agentos/graph.py`; it should not be mistaken for a complete native-core map.

### F09 — historical release advice conflicts with the current rails

- Instructions: `.claude/skills/agentos-babysit/SKILL.md:47` calls deployment
  the only quality check and `:49` prescribes a full local gate. Its quota
  advice at `:304` favors plain Git push/fetch without distinguishing an
  authorized fetch from a push to main.
- Current authority: `AGENTS.md:57` specifies focused behavioral proof and
  the operator landing path. `tools/operator.py:322` performs pre-landing
  proof before the existing landing helper. `tools/hooks/session_guard.py:137`
  rejects raw pushes to main; `.claude/settings.json` installs that hook.
- Applied correction: link to current focused proof/landing procedures,
  distinguish fetch/local-ref updates from main pushes, and keep pushes behind the
  existing landing rail. Do not recommend an unsolicited full-suite run or
  infer permission to push from API-quota advice.

## Duplication, use and remaining limits

The mission-authoring and babysitting guides duplicate mode, verification and
managed-clone instructions; the deployment guide repeats proof policy. Their
conflicting size, baseline and fallback paragraphs show the maintenance cost.
Use the short operator-process file's pattern: retain domain-specific failure
and recovery knowledge, then link to `AGENTS.md`, the executable authority and
current runbook instead of copying another policy paragraph. This is a content
maintenance recommendation, not a new requirement to use a helper.

No assigned file was proved unused or safe to delete. In particular,
`agentos/corpus.py:475` indexes tracked `.claude/skills` Markdown, and
`tests/test_corpus.py:605` treats those skills as canonical over local ignored
mirrors. The Claude adapter also deliberately supplies `--safe-mode`
(`agentos/runner/claude.py:27`, `:87`), so these project customizations are not
automatically active in every contained mission. External interactive skill
selection, hook execution and launcher invocation were not observed.

The operator-process SKILL lacks the YAML name/description frontmatter present
in neighboring skills. Its corpus readability and explicit links are clear;
external Claude discovery was not tested, so this is a limitation to verify,
not a claim that the file is unused or broken.

The deploy guide primarily describes the Mac LaunchAgent/keychain path. The
repo also has `agentos/core_supervisor.py` and `agentos/core_release.py` for the
Linux core. Host-specific entry points should be labeled before using the
procedure; no claim about today's deployed host follows from this source audit.
The weekly research-authoring skill and `tools/install-corpus-refresh.py`'s
daily index rebuild are different operations, not demonstrated duplicate jobs.

External Apple/Swift/Muse compatibility, prices, dated research numbers,
installed skills, deployed posture and visual/accessibility behavior were not
revalidated. Test citations establish where focused proof exists, not that it
ran or that every procedural sentence has mechanical coverage.

## Validation

Read-only lookup validation completed with actual exit **0**:

```sh
python3 -B tools/file_purpose.py --catalog corpus/research/repo-audit-pilot/batches/001-agent-instructions.json --check --json
```

The result contains **19 current regular-file records**, zero catalog
diagnostics, and `proof_status: not_run`. All assigned paths, relationship
and evidence targets, proof-module references and meaning digests were checked.
The initial pass checked 43 distinct assigned/evidence regular files. Nine
assigned instruction/overview files contain the documented wording changes;
the other 34 material regular files retained their pinned-base bytes. The
bounded prompt-consumer follow-up below adds two reviewed evidence files. The existing `meaning_sha256` helper reproduced every meaning
digest. `_regular(CLAUDE.md)` reports `symlink`, as expected. The exact Git
link target was checked separately. No test suite or live procedure was run.

The catalog bindings were refreshed after reviewing these wording changes.
Root owns integration and the affected existing proof/gates. If a reviewed
source changes again, a stale lookup remains advisory, not a new permission or
deployment requirement. The review publication date is 2026-11-08.


## Prompt-consumer follow-up

The existing prompt-registry gate exposed a missed dependency: the
`spec_baseline` passage in `.claude/skills/agentos-spec-authoring/SKILL.md` is
pinned by `tests/test_prompt_registry.py` and cited in
`corpus/brain-doctrine.md`. The spec-authoring record now lists both consumers,
adds the existing `test_prompt_registry` proof reference, and binds those two
reviewed evidence files. Other catalog records and their bindings are unchanged.
The assigned review count remains 20 paths; supporting evidence now covers
45 distinct regular files, not 45 fully audited source files.

The follow-up source review confirmed current focused-release, baseline
reduction and main-push guidance; the doctrine's unrelated sections remain
byte-identical. The Brain registration and expected version are both 4. The
registered scaffold is unchanged, while assembled provenance separately binds
the doctrine body. The new literal `spec_baseline` passage and digest match.

`source: repo` accurately describes this hand-maintained repository instruction
authority; its source citations remain in the body. `reviewed: 2026-11-08`
records the review date rather than claiming a vendor fetch. That field is
descriptive, not a freshness filter. The fixed-date corpus evaluation uses the
current repository with a frozen freshness clock; it is not a historical Git
replay. This review changed no fixture, threshold, query or runtime rule and
ran no tests or live calls.
