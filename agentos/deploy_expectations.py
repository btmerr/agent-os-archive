"""Candidate-side deployment expectation facts.

The continuous-deploy driver executes this module as a subprocess INSIDE the
deploy checkout being proved::

    python3 -B -m agentos.deploy_expectations --state-root <root>

It prints exactly one JSON object on stdout and exits 0. Because the
subprocess runs with the candidate checkout as its working directory, every
value reflects the candidate commit's own code — the policy registry as the
candidate declares it, the candidate's graph schema version, the candidate's
canary freshness window — never the running driver's imported modules. A
self-referential candidate (one that adds a policy-registry entry or bumps
the graph schema version) therefore proves against its own attestation facts
and deploys through the normal loop.

The payload is append-only: new keys may be added, existing keys and their
types never change. ``required_readiness`` carries ADDITIONAL readiness
assertions (dotted-path-to-value pairs) a candidate may demand on top of the
driver-owned fail-closed floor; it can never weaken that floor.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from typing import Sequence

from .engine_health import CANARY_MAX_AGE_SECONDS
from .graph import SCHEMA_VERSION
from .server import policy_identity

#: Stable payload schema identifier; the driver refuses anything else.
SCHEMA = "agentos.deploy-expectations.v1"


def expectations(state_root: Path) -> dict[str, object]:
    """The attestation facts a candidate ``serve`` must readiness-report."""
    version = SCHEMA_VERSION
    if 'AGENTOS_POSTGRES_CONFIG' in os.environ:
        from .storage.runtime import read_config
        from .storage.schema import VERSION
        read_config(os.environ['AGENTOS_POSTGRES_CONFIG'])
        version = VERSION
    return {
        "schema": SCHEMA,
        # The same function the server readiness handler uses, evaluated
        # against the candidate's own policy registry as imported here.
        "policy_digest": policy_identity(state_root)["digest"],
        "graph_schema_version": version,
        "canary_max_age_seconds": CANARY_MAX_AGE_SECONDS,
        "required_readiness": [],
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="agentos.deploy_expectations",
        description="Print candidate deployment expectation facts as JSON.")
    parser.add_argument(
        "--state-root", required=True, type=Path,
        help="state root of the deployment being proved")
    args = parser.parse_args(argv)
    print(json.dumps(expectations(args.state_root), sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
