# `.claude/*`, `AGENTS.md`, `CLAUDE.md` join `workflow.guarded_paths` — evidence and an open question

## Evidence

`workflow.guarded_paths` (`agentos/policy.py`) forces the full guarded lane
— verification and independent review — for writable paths that repeatedly
proved expensive to skip, even while `workflow.mode` is `fast`. The existing
default list and its owner decision (2026-07-30, recorded in the policy
entry's description) cover enforcement code (`agentos/service.py`,
`agentos/transitions.py`, `agentos/workflow.py`, `agentos/invariants.py`,
`agentos/graph.py`, `agentos/admission.py`), the UI (`agentos/web/*`), and
`FLOOR_MODULES` — safety-floor, approval, and release-gate machinery
(`agentos/policy.py`, `agentos/verification_preflight.py`,
`agentos/overseer.py`, `agentos/repositories.py`, `agentos/principals.py`,
`agentos/routing.py`, `agentos/routing_policy.json`, `tools/test_gate.py`).

None of those inventories name `.claude/*`, `AGENTS.md`, or `CLAUDE.md`.
Those files are not enforcement code and carry no churn/defect history the
way the 2026-07-30 decision cites for the UI — but they are the surfaces
that tell an agent (this one included) what it is authorized to do, which
conventions to follow, and which process guardrails apply. A mission that
edits one of them can reprogram the instructions future missions — and
future agent *sessions* — read as authoritative, which is a distinct risk
class from ordinary code churn: fast mode's whole premise is "skip
verification and review because the change is low-risk," and a change to
agent-instruction content is never low-risk by that test, regardless of how
often the file actually changes or how clean its defect history is.

Corroborating signal already in the repo: `AGENTS.md` is already listed in
`AdmissionController.SERIALIZE_ON_OVERLAP_FILES`
(`agentos/admission.py:34-36`) — concurrent missions editing it have
observed-collision history significant enough to serialize admission on
overlap. That is evidence the file already needed *some* extra handling; it
is narrower than what this change adds, see "Open question" below.

## Change made

- Added `AGENT_INSTRUCTION_PATHS = (".claude/*", "AGENTS.md", "CLAUDE.md")`
  to `agentos/policy.py`, alongside `FLOOR_MODULES`, as a conformance
  inventory analogous to it.
- Added `.claude/*`, `AGENTS.md`, and `CLAUDE.md` to the
  `workflow.guarded_paths` default list in `agentos/policy.py`.
- Extended the `workflow.guarded_paths` policy entry's description and
  `risk_note` to reference `AGENT_INSTRUCTION_PATHS` and explain that
  agent-instruction files are guarded for authority-reprogramming risk, not
  churn or defect history, and to point at this note for the open question
  below.
- Extended `tests/test_guarded_paths.py`'s `FLOOR_MODULES` /
  `PROTECTED_ADMISSION_PREFIXES` conformance test to also cover
  `AGENT_INSTRUCTION_PATHS`, plus literal assertions that `.claude/*`,
  `AGENTS.md`, and `CLAUDE.md` are present in the default list, and a direct
  check that representative paths under each pattern take the guarded lane.

No runtime scanning, hashing, or content validation of these files was
added — this change only ensures missions touching them can never take the
fast lane. `AdmissionController.PROTECTED_ADMISSION_PREFIXES` and
`SERIALIZE_ON_OVERLAP_FILES` (`agentos/admission.py`) were **not** touched.

## Open question — full admission-time serialization?

`workflow.guarded_paths` and `AdmissionController.PROTECTED_ADMISSION_PREFIXES`
answer different questions: guarded_paths controls whether a single mission's
*own* pipeline runs verification/review; `PROTECTED_ADMISSION_PREFIXES`
controls whether *concurrent* missions touching enforcement code are
serialized at admission time so two of them can't race each other's changes
to the machinery that adjudicates missions (`agentos/admission.py:21-27`).

This change puts `.claude/*`, `AGENTS.md`, and `CLAUDE.md` in the first
bucket (every touching mission is fully verified and reviewed) but
deliberately leaves them out of the second: whether concurrent missions
editing agent-instruction files should also be serialized at admission —
the same treatment `agentos/service.py` et al. get — is still open.

Today `AGENTS.md` alone gets a narrower version of that protection via
`SERIALIZE_ON_OVERLAP_FILES`, which only serializes when two missions'
writable paths literally overlap on the *same* hot file — it does not
serialize, e.g., one mission on `AGENTS.md` against another on
`.claude/skills/x/SKILL.md`, the way full `PROTECTED_ADMISSION_PREFIXES`
membership would (any mission touching the prefix collides with any other
mission touching it, per `AdmissionController._touches_protected`). Neither
`.claude/*` nor `CLAUDE.md` has any admission-time protection today.

Arguments for extending `PROTECTED_ADMISSION_PREFIXES` to
`AGENT_INSTRUCTION_PATHS`: two concurrent missions independently rewriting
agent-authority content are exactly the race the enforcement-layer
protection exists to prevent, and the risk argument above (authority
reprogramming) applies equally at admission time. Arguments against: it
would serialize on `.claude/*` and `CLAUDE.md` with no observed-collision
evidence yet — `SERIALIZE_ON_OVERLAP_FILES`'s own doc comment
(`agentos/admission.py:29-33`) is explicit that entries require *observed*
collision history, not a general heuristic, and none has been recorded for
these paths.

This mission does not resolve that question or touch
`agentos/admission.py`. It is left for a future mission, informed by
whichever way the evidence (or an actual observed collision) points.
