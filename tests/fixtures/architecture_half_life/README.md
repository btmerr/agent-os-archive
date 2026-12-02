# Architecture Half-life Fixtures

Declarative snapshots for the artifact/view dependency-direction promise
(README Principle 1: “Human-readable views are generated from artifacts,
never the reverse” — `agentos/graph.py` must not import view layers at
module level).

- `clean.py` — module-level imports only from non-view layers (no violation).
- `violating.py` — identical to `clean.py` plus a module-level
  `import agentos.server` (single deterministic violation).

Manifests:

- `stable.json` — all snapshots are `clean.py` → trend `stable`.
- `degrading.json` — baseline clean, then `violating.py` with no superseding
  Decision → trend `degrading`, naming the contributing mission.
- `superseded.json` — same violating snapshot but with a
  `superseding_decision` reference → trend `superseded` rather than degrading.
- `uncertain.json` — snapshots reference mission/decision ids absent from the
  graph → report marks them `uncertain` rather than silently omitting.
