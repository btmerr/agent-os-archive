# Dependency policy

Decided by Brian 2026-07-21 after the APNs dependency incident. This makes the
previously informal "stdlib-only" stance an explicit, tiered policy.

## Why a policy exists

Three load-bearing facts about this system:

1. **Executors are sandboxed and verification is hermetic.** Missions run
   under kernel-enforced write containment (`agentos/runner/sandbox.py`) and
   the canonical gate (`tools/test_gate.py`) must pass offline on any
   checkout. Dependency installation inside that boundary is a failure class
   we choose not to have.
2. **Agents write to this repository.** A freely growable dependency manifest
   is a supply-chain vector aimed at our own pipeline — the same
   self-amendment threat class that keeps enforcement files
   (`agentos/service.py`, `agentos/transitions.py`, `agentos/overseer.py`)
   behind reviewed missions.
3. **Deploy-anywhere is a product goal.** `python3 -m agentos` on a fresh
   machine, before any setup wizard exists, is how the second machine
   (jamburgr) came up. Every dependency is a future wizard step.

## The tiers

**Tier 1 — enforcement core: stdlib only, no exceptions.** Everything the
authority chain runs through: the service/state machine, transitions,
overseer, graph, runner, server, brain, oracle transports, and the canonical
test gate. If a need appears here, the answer is design change, not a
dependency.

**Tier 2 — edges: declared, pinned exceptions allowed.** Leaf modules whose
job is talking to an external protocol may take a dependency when
reimplementation would be reckless. The standing rule: **never reimplement
security primitives.** Current exceptions, declared in `pyproject.toml`:

- `cryptography>=42` — APNs ES256 token signing (`agentos/apns.py`).
- `httpx[http2]>=0.27` — APNs requires HTTP/2 (`agentos/apns.py`); also the
  transport for the terminal cockpit client (`agentos/tui.py`).
- `webauthn==3.0.1` (optional extra `auth`; approved multi-user identity
  plan, 2026-09-29) — Duo Labs' WebAuthn protocol verification through
  `agentos/governance_webauthn.py`. Reimplementing authenticator signature and
  attestation verification is not allowed. The leaf adapter lazy-loads the
  exact qualified version; absence or a version mismatch reports
  `governance.webauthn_unavailable`. It also enforces first-party origin,
  account binding, user verification and counter-risk policy. Declaring this
  dependency does not activate multi-user login or relax admission gates.
- `textual>=1.0` (optional extra `tui`; owner grant 2026-07-25) — the
  terminal cockpit widgets (`agentos/tui_app.py`), lazy-imported by
  `agentos tui`; absence yields an install hint, never an import break.
  A client-only surface: it never touches the enforcement core.
- `coverage>=7` (optional dev tool, intentionally unpinned and not declared
  in `pyproject.toml`; `tools/slopcheck.py --coverage-data` lazy-imports it
  with an install hint; never imported by `agentos/`).
- `ast-grep` (optional binary, Homebrew `ast-grep` / `sg`; same slopcheck
  owner grant — dev-tool only). Used exclusively by `tools/slopfix.py` to
  apply the rewrite rules under `tools/slop-rules/`; never imported by
  `agentos/`, never invoked by CI, the canonical gate, or deploy gating.

Modules in this tier must degrade cleanly when the dependency is absent
(lazy import; the feature reports itself unavailable rather than breaking
import of the package).

**Tier 3 — web cockpit: self-contained, no external requests.** No CDN
scripts, no external fonts or styles. The cockpit is Tailscale-only and
PWA-offline; vendored assets live in `agentos/web/vendor/` with pinned
filenames. Visualization is hand-rolled SVG in the house style — a charting
library would be a Tier 3 exception and none is currently granted.

## Adding an exception

1. State the need and why reimplementation is wrong (security primitives and
   protocol stacks qualify; convenience does not).
2. Pin it in `pyproject.toml` with a floor version and install it in the
   dedicated Mac runtime used by continuous deployment. The exact-main release
   gate runs with that same interpreter and installed dependency set.
3. Lazy-import at the use site with a clean absence path.
4. Land it through a reviewed mission, never a direct push: `pyproject.toml`
   and the deployment runtime instructions are treated as
   enforcement-adjacent.
5. Record the exception in this document's Tier 2 list in the same change —
   the docs-consistency discipline applies here as everywhere.

## What this policy is not

It is not permanent austerity. At productization the calculus changes
(packaging, installers, a real dependency audit process), and this document
should be revisited then — deliberately, in one sitting, not by accretion.
