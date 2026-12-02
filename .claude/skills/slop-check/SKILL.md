---
name: slop-check
description: Measure and review a codebase or PR for AI slop — complexity erosion, verbosity, clones, and the SlopCodeBench anti-pattern taxonomy. Use when reviewing agent-written PRs/missions, when a module "feels bloated", before approving long-horizon iterative work, or on a schedule to catch compounding degradation. Runs tools/slopcheck.py FIRST, then reads only what the numbers localize.
---

# Slop check — measured, not vibes

Source: **SlopCodeBench** (arXiv 2603.24755, Orlanski et al.). Its two facts
drive this skill's shape:

1. Agent code degrades **while pass rates stay flat** — erosion rose in 80%
   of agent trajectories and verbosity in 89.8%, vs. human-maintained repos
   (verbosity 0.15 ± 0.06, erosion 0.31 ± 0.17; agents: 0.33 / 0.68).
2. **Prompting alone does not work.** An anti-slop prompt cut initial
   verbosity ~34%, but the degradation *slope* was unchanged and cost rose
   30–48%. Only repeated measurement with tooling catches the compounding.

Therefore: never review for slop by reading first. Measure, localize, read,
judge. And gate the **delta**, not the snapshot — a codebase that measures
0.78 erosion isn't fixed today, but a PR that moves 0.756 → 0.778 is doing
damage today.

## Step 1 — measure

```
python3 tools/slopcheck.py <dirs> --baseline origin/main    # PR / worktree
python3 tools/slopcheck.py <dirs> --rev REV --baseline REV0 # audit two revs
python3 tools/slopcheck.py --self-test                      # tool sanity
```

Stdlib-only. Metrics (paper-faithful):

- **erosion** = Σ mass(f) for CC > 10 / Σ mass(f), mass = CC · √SLOC.
  "How much of the code's complexity lives in god functions."
- **verbosity** = |pattern-flagged ∪ clone lines| / LOC.
  Flags: identity comprehensions, assign-then-return, trivial wrappers,
  boolean-return ladders, silent/reraise-only excepts, ≥8-elif ladders,
  `== True/False`, `len(x) == 0`. Clones: 6-line normalized windows seen
  twice anywhere.

Scope limits, stated honestly: CC and pattern flags are Python-only; JS/TS
gets clone-based verbosity only. The flag set is a high-signal subset of the
paper's 137 ast-grep rules, not a port.

## Step 2 — interpret

| Signal | Reading |
| --- | --- |
| verbosity ≤ ~0.15 | human-baseline territory; fine |
| verbosity ≥ ~0.25 | agent-slop territory; read the worst files |
| erosion delta > +0.01 on a PR | complexity is concentrating; ask why |
| high-CC count grows with no new feature surface | pure degradation |
| same function tops the mass list release after release | it's the sink — decision logic is defaulting into it |

Deltas outrank absolutes. A mature codebase can live above the human erosion
baseline (deep reducers, protocol handlers); what it must not do is *climb*
release after release. That climb is the paper's signature failure.

## Step 3 — read what the tool localized

Read only the top mass functions and worst-verbosity files. Check against the
paper's taxonomy — this is the human half the metrics can't do:

- verbose constructions where a concise idiom exists
- single-use intermediates that carry no name value
- defensive scaffolding: try/except or checks guarding conditions that
  cannot occur, or that swallow errors the system elsewhere relies on seeing
- unnecessary casts and type ceremony
- trivial wrappers and pass-through helpers
- heavy nesting; if/else ladders where a dispatch dict/table fits
- god functions accreting every new decision point (the erosion sink)
- copy-paste scaffolds repeated per branch/command instead of extracted once
- comments a human wouldn't write (narrating the obvious, apologizing)

## Step 4 — judge, with these overrides

- **A flag is a pointer, not a verdict.** Some silent excepts are
  load-bearing (e.g. best-effort notification paths); some duplication is
  the deliberate two-instances-yet rule. Cite the reason when you keep one.
- **Never "fix" slop by deleting checks that enforce invariants.** In this
  repo, error containment in service/transitions/graph code is enforcement
  surface (AR-9): treat de-slopping there as high-risk review, not cleanup.
- **Don't churn for the metric.** The fix for erosion is extracting decision
  logic at natural seams, not splitting a coherent function to duck CC 10.

## Step 5 — record and repeat

- On agent-os PR review: run with `--baseline origin/main`; a worsened
  erosion/verbosity delta is a named review finding (blocker only if the PR's
  own new code is the cause and a cheaper shape exists at equal behavior).
- Periodic audit: rev-vs-rev across a week of merges; file the top sink
  functions as refactor ideas in the graph rather than leaving them to grow.
- One-time cleanups don't hold (the paper's core result). The value is the
  cadence: measure at every checkpoint where iteration resumes.

## Known dogfood result (2026-07-27)

One day of merged missions on main (bf1ae68 → 5d1d36f): erosion
0.756 → 0.778, high-CC functions 265 → 307, verbosity flat at 0.025.
The codebase is terse (verbosity far below human baseline) but concentrating:
`server.py` `do_POST` CC 150 → 180 in that one day. The erosion sink is the
route if-ladder — exactly the paper's "decision points default into the
already-complex function" pattern.

## Ratchet machinery (redesigned 2026-08-29, commit 1852b852)

The measurement doctrine above is unchanged; the enforcement around it is
new, and hand-editing baselines is now refused by construction.

- `tools/slopcheck_baselines.json` is GENERATED: numeric
  `ceilings`/`observations`/`hotspots` only, canonical ordering, ~3KB.
  Regenerate with `python3 tools/slopcheck.py ratchet-baselines --write`;
  a second run must be byte-identical. Any mission touching the file
  verifies with the generator plus
  `git diff --exit-code -- tools/slopcheck_baselines.json`.
- `tools/slopcheck_debt_ledger.json` holds the prose: `debt_explanations`
  records (the old `_raised_by` history) and `ceiling_authorization`
  records `{kind, owner_decision, subject, measure, ceiling}`. Except for
  the `AGENTS.md` allowance of up to 50 added LOC per change while both
  complexity measures stay within their ceilings, a ceiling may only rise
  with an exact matching authorization. Reductions pass without rerecording.
  Feature work does not create another exception. The operator records
  authorizations only for
  mechanical composition effects, not authored clone debt — de-clone the
  code instead (two PRs were respun for this on day one).
- Three monotone repo counters ride the same gate and may only shrink:
  MissionService forwarding-method count, required-dependency
  `getattr(self, ..., default)` count, and unknown
  architecture-module-map fields. Registering a new module all-unknown is
  therefore refused — declare its facts (see agentos-spec-authoring).
- Merge conflicts on the baselines file auto-resolve at mechanical
  redelivery by regenerate-on-composed-tree; any other conflicting file
  still stops for judgment.
