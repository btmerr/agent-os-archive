# Operator Brain — live proof (2026-07-20)

Phase 1b's acceptance run: the resident brain took a typed owner intent and
recovered a real stuck mission with **no Claude Code session in the loop**.
The graph is the proof artifact; every step below is a node.

## The run

Surface: `https://jammy.example.ts.net/brain` (typed in the composer, sent
through `POST /api/v1/brain/message`). Serve was running with
`AGENTOS_BRAIN=on` via `tools/serve-login.sh`.

| Step | Node | What happened |
|---|---|---|
| Owner intent | Memory `01KY0YK1VYWHXKCPPGS3V1SB9H` | "Recover mission 01KY0PTD5YPHK7MF (the notification digest work): retry its run and watch it through to delivery. Escalate to me if it fails again." |
| Brain decision | Event `01KY0YM763VTDSEY5DRGHSRAZE` | One claude transport turn chose `retry_run` and recorded the rationale: intent directly authorizes the recovery; RECOVERY_REQUIRED is a valid retry state. |
| Brain action | Event `01KY0YMHSXZV6XWMQ10J6E5FYD` | `service.retry_run` executed; status `success`. |
| Mission effect | Mission `01KY0PTD5YPHK7MFC6QBZB6P24` | RECOVERY_REQUIRED → APPROVED (re-queued; pipeline dispatches on a free engine slot). |

The whole exchange renders as a conversation on `/brain` — intent, rationale,
action, and result — and the brain keeps watching: subsequent world-digest
changes re-run the loop, and a repeat failure escalates per the standing
intent (approve/answer-decision actions always escalate to a human Decision).

## What this proves

- Intent enters through a product surface (phone-usable), not a CLI.
- Reasoning, action, and effect are graph-recorded with full provenance.
- The consequential-action boundary held: `retry_run` is a non-ask action and
  executed; approvals still require a human tap (`operator_brain.authorization`
  Decisions).
- Idle cost control held: driver ticks between changes ran `sense()` only —
  model turns happened only on the owner message and world-digest changes
  (`tests/test_brain_server.py BrainDriverTest`).

## Known rough edges (Phase 2 candidates)

- `run_until_idle` reports `terminal` whenever ANY mission sits in
  DRAFT_READY — with a busy queue that's nearly always. Harmless (wake/digest
  still re-runs the loop) but the status label is noisy; scope terminality to
  missions the intent references.
- The in-app browser pane could not prove tap targeting on the fixed-position
  Send button (submit path proven via keyboard/requestSubmit). Real-device
  proof on Brian's phone is the acceptance gate.
