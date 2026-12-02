"""Native request replay, bound by the server to an authenticated principal.

The reservation and exact response bracket an existing handler. They are not
atomic with its domain writes: response loss remains ambiguous, never a reason
to rerun a mutation. Domain commands use the separate atomic command store.
"""

import threading
import time
from uuid import uuid4

from agentos.idempotency import Decision, RequestIdempotency


class RequestReplay:
    validate_key = staticmethod(RequestIdempotency.validate_key)

    def __init__(self, database, resolve_scope):
        self.database = database
        self.resolve_scope = resolve_scope
        self.instance_id = str(uuid4())
        self._condition = threading.Condition()

    def begin(self, principal_id, key, route, request_digest, *, follower_timeout=30.0):
        if not self.validate_key(key):
            raise ValueError("idempotency.invalid_key")
        scope = self.resolve_scope(principal_id)
        deadline = time.monotonic() + follower_timeout
        while True:
            with self._condition:
                with self.database.transaction(scope) as conn:
                    # A unique-key insert serializes contenders even across
                    # hosts. Do not hold a connection while a follower waits.
                    unknown = conn.execute("SELECT unknown_replay_owner(%s) AS unknown", (key,)).fetchone()["unknown"]
                    if not unknown:
                        now = time.time()
                        inserted = conn.execute(
                            "INSERT INTO request_replay(workspace_id,principal_id,key,route,request_digest,state,owner_instance,created_at,updated_at) "
                            "VALUES(%s,%s,%s,%s,%s,'pending',%s,%s,%s) ON CONFLICT DO NOTHING RETURNING key",
                            (scope.workspace, scope.principal, key, route, request_digest, self.instance_id, now, now)).fetchone()
                        if inserted:
                            return Decision("execute")
                    row = conn.execute("SELECT * FROM request_replay WHERE workspace_id=%s AND principal_id=%s AND key=%s",
                                       (scope.workspace, scope.principal, key)).fetchone()
                    if row is None:
                        return Decision("ambiguous")
                    if (row["route"], row["request_digest"]) != (route, request_digest):
                        return Decision("conflict")
                    if row["state"] == "completed":
                        return Decision("replay", row["response_status"], row["response_json"])
                    if row["state"] == "ambiguous" or row["owner_instance"] != self.instance_id:
                        return Decision("ambiguous")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return Decision("ambiguous")
                self._condition.wait(remaining)

    def complete(self, principal_id, key, route, request_digest, status, response_json):
        scope = self.resolve_scope(principal_id)
        with self._condition:
            with self.database.transaction(scope) as conn:
                updated = conn.execute(
                    "UPDATE request_replay SET state='completed',response_status=%s,response_json=%s,updated_at=%s "
                    "WHERE workspace_id=%s AND principal_id=%s AND key=%s AND route=%s AND request_digest=%s "
                    "AND state='pending' AND owner_instance=%s",
                    (status, response_json, time.time(), scope.workspace, scope.principal, key, route,
                     request_digest, self.instance_id))
                if updated.rowcount != 1:
                    raise RuntimeError("idempotency reservation ownership was lost")
            self._condition.notify_all()
