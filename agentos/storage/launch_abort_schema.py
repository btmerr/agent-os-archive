"""Version 23: retain launch identities proven never to have entered execution."""

import hashlib

DDL = """
ALTER TABLE agentos.launch_reservations DROP CONSTRAINT launch_reservations_status_check;
ALTER TABLE agentos.launch_reservations ADD CONSTRAINT launch_reservations_status_check
 CHECK(status IN ('reserved','resolved','reconciliation_required','aborted'));
"""
DIGEST = hashlib.sha256(DDL.encode()).hexdigest()


def install(conn, runtime_role):
    conn.execute(DDL)
    conn.execute("INSERT INTO agentos.schema_versions VALUES(23,%s)", (DIGEST,))
