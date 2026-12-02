"""Shared effect execution and the service's SQLite persistence adapter."""

from __future__ import annotations

import threading
import time
from typing import Callable

from .graph import Graph, Node
from .ids import utc_now


class WorkflowEffectDriver:
    """Execute committed intents using subclass claim and receipt operations.

    Both backends share intent validation, heartbeat, callback dispatch and
    failure reporting. Persistence methods own their transaction boundaries.
    """

    WORKFLOW_EFFECT_DELIVERY = "workflow_effect_delivery"
    WORKFLOW_EFFECT_FAILURE = "workflow_effect_failure"
    _WORKFLOW_EFFECT_LEASE_SECONDS = 300
    _WORKFLOW_EFFECT_BATCH_LIMIT = 64

    def __init__(
        self,
        graph: Graph,
        *,
        owner: str,
        execute_effect: Callable[[str, dict, dict], dict],
        on_effect_delivered: Callable[[str, dict, dict], None],
        on_effect_failed: Callable[[Node, dict, Node], None],
        error_type: type[Exception],
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.graph = graph
        self._owner = owner
        self._execute_effect = execute_effect
        self._on_effect_delivered = on_effect_delivered
        self._on_effect_failed = on_effect_failed
        self._error_type = error_type
        self._clock = clock
        self._drive_lock = threading.RLock()

    def drive(
        self, *, transition_event_id: str | None = None,
        now: float | None = None, limit: int = _WORKFLOW_EFFECT_BATCH_LIMIT,
    ) -> list[dict]:
        """Deliver due effects in transition order under a renewable fence."""
        outcomes: list[dict] = []
        with self._drive_lock:
            for _ in range(max(
                    0, min(int(limit), self._WORKFLOW_EFFECT_BATCH_LIMIT))):
                clock = float(self._clock() if now is None else now)
                row = self.claim(
                    transition_event_id=transition_event_id, now=clock)
                if row is None:
                    break
                stop = threading.Event()
                lost: list[Exception] = []
                heartbeat = None
                try:
                    self.renew(row, now=clock)
                    if now is None:
                        interval = max(
                            0.05,
                            min(5.0, self._WORKFLOW_EFFECT_LEASE_SECONDS / 3))

                        def renew() -> None:
                            while not stop.wait(interval):
                                try:
                                    self.renew(row, now=self._clock())
                                except Exception as exc:
                                    lost.append(exc)
                                    return

                        heartbeat = threading.Thread(
                            target=renew, daemon=True,
                            name=f"workflow-effect-{row['ordinal']}",
                        )
                        heartbeat.start()
                    result = self.execute(row, claim_checked=True)
                    if lost:
                        raise lost[0]
                    self.renew(
                        row, now=float(self._clock() if now is None else now))
                    receipt = self.complete(row, result)
                    outcomes.append({
                        "effect_id": row["effect_id"], "effect": row["effect"],
                        "delivered": True, "receipt_id": receipt.id,
                    })
                    self._on_effect_delivered(row["effect"], row, result)
                except Exception as exc:
                    failure_receipt = self.release(
                        row, exc,
                        now=float(self._clock() if now is None else now),
                    )
                    dead_lettered = failure_receipt is not None
                    outcomes.append({
                        "effect_id": row["effect_id"], "effect": row["effect"],
                        "delivered": False, "dead_lettered": dead_lettered,
                        "error": str(
                            getattr(exc, "code", type(exc).__name__))[:160],
                    })
                    if failure_receipt is not None:
                        mission = self.graph.get(str(row["mission_id"]))
                        if mission is not None:
                            try:
                                self._on_effect_failed(
                                    mission, row, failure_receipt)
                            except Exception:
                                pass
                finally:
                    stop.set()
                    if heartbeat is not None:
                        heartbeat.join(timeout=1)
        return outcomes

    def execute(
        self, row: dict, *, claim_checked: bool = False,
        now: float | None = None,
    ) -> dict:
        if not claim_checked:
            self.renew(row, now=float(self._clock() if now is None else now))
        event = self.graph.require(str(row["transition_event_id"]))
        payload = event.payload
        effects = payload.get("effects")
        ordinal = int(row["ordinal"])
        if (event.type != "Event"
                or payload.get("kind") != "workflow.transition"
                or payload.get("mission") != row["mission_id"]
                or int(payload.get("version") or -1)
                    != int(row["workflow_version"])
                or not isinstance(effects, list)
                or ordinal < 0
                or ordinal >= len(effects)
                or effects[ordinal] != row["effect"]):
            raise self._error_type(
                "workflow_effect.intent_mismatch", row["effect_id"])
        return self._execute_effect(str(row["effect"]), row, payload)


class WorkflowEffectQueue(WorkflowEffectDriver):
    """SQLite persistence for the shared workflow-effect driver."""

    def claim(
        self, *, transition_event_id: str | None, now: float,
    ) -> dict | None:
        owner = self._owner
        with self.graph.transaction() as tx:
            params: list[object] = [now]
            event_filter = ""
            if transition_event_id is not None:
                event_filter = " AND candidate.transition_event_id=?"
                params.append(transition_event_id)
            rows = tx.connection.execute(
                "SELECT candidate.* FROM workflow_effect_outbox AS candidate"
                " WHERE candidate.delivered_at IS NULL"
                " AND candidate.failed_at IS NULL"
                " AND candidate.next_attempt_at<=?"
                + event_filter
                + " AND NOT EXISTS (SELECT 1 FROM workflow_effect_outbox AS prior"
                " WHERE prior.transition_event_id=candidate.transition_event_id"
                " AND prior.ordinal<candidate.ordinal"
                " AND prior.delivered_at IS NULL AND prior.failed_at IS NULL)"
                " ORDER BY candidate.created_at,candidate.transition_event_id,"
                " candidate.ordinal LIMIT 64",
                params,
            ).fetchall()
            for row in rows:
                prior_owner = row["claim_owner"]
                lease_until = float(row["lease_until"] or 0)
                if prior_owner is not None:
                    if lease_until > now:
                        continue
                prior_claim_version = int(row["claim_version"])
                changed = tx.execute(
                    "UPDATE workflow_effect_outbox SET claim_owner=?,"
                    " claim_version=claim_version+1,lease_until=?,"
                    " attempt_count=attempt_count+1"
                    " WHERE effect_id=? AND delivered_at IS NULL"
                    " AND failed_at IS NULL AND claim_version=?"
                    " AND claim_owner IS ?"
                    " AND (claim_owner IS NULL OR lease_until<=?)",
                    (
                        owner, now + self._WORKFLOW_EFFECT_LEASE_SECONDS,
                        row["effect_id"], prior_claim_version, prior_owner, now,
                    ),
                ).rowcount
                if changed != 1:
                    continue
                claimed = tx.connection.execute(
                    "SELECT * FROM workflow_effect_outbox WHERE effect_id=?",
                    (row["effect_id"],),
                ).fetchone()
                return dict(claimed)
            return None

    def renew(self, row: dict, *, now: float) -> None:
        with self.graph.lock, self.graph.operational() as conn:
            changed = conn.execute(
                "UPDATE workflow_effect_outbox SET lease_until=?"
                " WHERE effect_id=? AND delivered_at IS NULL"
                " AND failed_at IS NULL AND claim_owner=? AND claim_version=?",
                (
                    now + self._WORKFLOW_EFFECT_LEASE_SECONDS, row["effect_id"],
                    row["claim_owner"], row["claim_version"],
                ),
            ).rowcount
        if changed != 1:
            raise self._error_type(
                "workflow_effect.claim_lost", row["effect_id"])
        row["lease_until"] = now + self._WORKFLOW_EFFECT_LEASE_SECONDS

    def complete(self, row: dict, result: dict) -> Node:
        delivered_at = utc_now()
        with self.graph.transaction() as tx:
            current = tx.connection.execute(
                "SELECT delivered_at,failed_at,claim_owner,claim_version"
                " FROM workflow_effect_outbox WHERE effect_id=?",
                (row["effect_id"],),
            ).fetchone()
            if (current is None or current["delivered_at"] is not None
                    or current["failed_at"] is not None
                    or current["claim_owner"] != row["claim_owner"]
                    or int(current["claim_version"]) != int(row["claim_version"])):
                raise self._error_type(
                    "workflow_effect.claim_lost", row["effect_id"])
            receipt = tx.put_node(
                "Receipt",
                {
                    "effect": self.WORKFLOW_EFFECT_DELIVERY,
                    "intent": row["effect"],
                    "effect_id": row["effect_id"],
                    "transition_event": row["transition_event_id"],
                    "mission": row["mission_id"],
                    "workflow_version": row["workflow_version"],
                    "ordinal": row["ordinal"],
                    "claim_version": row["claim_version"],
                    "delivered_at": delivered_at,
                    "delivery_scope": "local_authoritative_effect",
                    "result": dict(result),
                },
                {"creator": "agentos", "mission": row["mission_id"]},
            )
            tx.put_edge(
                receipt.id, str(row["transition_event_id"]), "receipt_of")
            changed = tx.execute(
                "UPDATE workflow_effect_outbox SET delivered_at=?,receipt_id=?,"
                " claim_owner=NULL,lease_until=NULL,last_error=NULL"
                " WHERE effect_id=? AND delivered_at IS NULL"
                " AND failed_at IS NULL"
                " AND claim_owner=? AND claim_version=?",
                (
                    delivered_at, receipt.id, row["effect_id"],
                    row["claim_owner"], row["claim_version"],
                ),
            ).rowcount
            if changed != 1:
                raise self._error_type(
                    "workflow_effect.claim_lost", row["effect_id"])
            return receipt

    def release(
        self, row: dict, exc: Exception, *, now: float,
    ) -> Node | None:
        attempt = max(1, int(row.get("attempt_count") or 1))
        error = str(getattr(exc, "code", type(exc).__name__))[:300]
        with self.graph.transaction() as tx:
            current = tx.connection.execute(
                "SELECT delivered_at,failed_at,claim_owner,claim_version"
                " FROM workflow_effect_outbox WHERE effect_id=?",
                (row["effect_id"],),
            ).fetchone()
            if (current is None or current["delivered_at"] is not None
                    or current["failed_at"] is not None
                    or current["claim_owner"] != row["claim_owner"]
                    or int(current["claim_version"]) != int(
                        row["claim_version"])):
                return None
            failed_at = utc_now()
            receipt = tx.put_node(
                "Receipt",
                {
                    "effect": self.WORKFLOW_EFFECT_FAILURE,
                    "intent": row["effect"],
                    "effect_id": row["effect_id"],
                    "transition_event": row["transition_event_id"],
                    "mission": row["mission_id"],
                    "workflow_version": row["workflow_version"],
                    "ordinal": row["ordinal"],
                    "attempt_count": attempt,
                    "failed_at": failed_at,
                    "error": error,
                    "operator_action":
                        "inspect the transition and explicitly choose recovery",
                },
                {"creator": "agentos", "mission": row["mission_id"]},
            )
            tx.put_edge(
                receipt.id, str(row["transition_event_id"]), "receipt_of")
            tx.put_edge(receipt.id, str(row["mission_id"]), "receipt_of")
            attention = tx.put_node(
                "Receipt", {
                    "effect": "state_notification",
                    "channel": "in_app",
                    "mission": row["mission_id"],
                    "state": "WORKFLOW_EFFECT_FAILED",
                    "transition": row["effect_id"],
                    "title": "Review failed workflow effect",
                    "body": f"Review receipt {receipt.id} before choosing "
                            f"recovery for mission {row['mission_id']}.",
                    "event_class": "workflow_effect_failed",
                    "action": "Review",
                    "requires_action": True,
                    "enqueued_at": now,
                    "queued": False,
                }, {"creator": "agentos", "mission": row["mission_id"]})
            tx.put_edge(attention.id, str(row["mission_id"]), "receipt_of")
            tx.execute(
                "UPDATE workflow_effect_outbox SET failed_at=?,"
                " failure_receipt_id=?,claim_owner=NULL,lease_until=NULL,"
                " last_error=?"
                " WHERE effect_id=? AND delivered_at IS NULL AND failed_at IS NULL"
                " AND claim_owner=? AND claim_version=?",
                (
                    failed_at, receipt.id, error, row["effect_id"],
                    row["claim_owner"], row["claim_version"],
                ),
            )
            return receipt
