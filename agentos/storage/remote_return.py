"""Return a remote run's candidate bytes and receipt into the authoritative store.

The remote supervisor owns execution only. Once the laptop has synced the
run directory, this records what came back, exactly once per remote Run: the
handoff identity (base, branch, head), and the synced outcome and engine
stdio as private blobs with their digests, on a Receipt bound to the remote
Run. Adoption of the candidate into the local pipeline stays with the
service; nothing here transfers a branch or judges the bytes.
"""

from pathlib import Path
import hashlib
import json

from .database import StorageError

RECEIPT_EFFECT = "remote_candidate_returned"
FILES = ("outcome", "engine/stdout", "engine/stderr")
MAX_BYTES = 8 * 1024 * 1024


def validate_outcome(run, outcome):
    """The original Run, never its Mission, binds returned effort evidence."""
    from agentos.runner.remote import validate_execution_effort_evidence
    binding = run.payload.get('remote_execution_effort')
    if binding is None:
        return None
    if (not isinstance(binding, dict) or binding.get('run_id') != run.id
            or binding.get('engine') != run.payload.get('engine')
            or not isinstance(outcome, dict) or outcome.get('run_id') != run.id):
        raise StorageError('storage.remote_effort_binding_invalid')
    return validate_execution_effort_evidence(binding, outcome.get('execution_effort'))


def _receipt_effort(run, body, blobs):
    if run.payload.get('remote_execution_effort') is None:
        return None
    allocation = run.payload.get('allocation') or {}
    if (body.get('run') != run.id or body.get('host') != run.payload.get('execution_host')
            or body.get('base_commit') != allocation.get('base_commit')
            or body.get('branch') != allocation.get('branch_name')):
        raise StorageError('storage.remote_effort_receipt_mismatch')
    artifact = (body.get('artifacts') or {}).get('outcome')
    if not isinstance(artifact, dict) or not isinstance(artifact.get('body_ref'), dict) or blobs is None:
        raise StorageError('storage.remote_effort_artifact_missing')
    reference = artifact['body_ref']
    if not {'sha256', 'bytes'} <= reference.keys():
        raise StorageError('storage.remote_effort_artifact_invalid')
    try:
        data = blobs.read(reference)
    except (StorageError, ValueError) as exc:
        if str(exc) == 'storage.blob_unavailable':
            raise StorageError('storage.remote_effort_artifact_unavailable') from exc
        if str(exc) in {'storage.blob_invalid', 'storage.blob_digest_mismatch',
                        'storage.invalid_blob_reference', 'storage.invalid_blob_digest'}:
            raise StorageError('storage.remote_effort_artifact_invalid') from exc
        raise
    if len(data) != artifact.get('bytes') or hashlib.sha256(data).hexdigest() != artifact.get('sha256'):
        raise StorageError('storage.remote_effort_artifact_mismatch')
    try:
        outcome = json.loads(data)
    except ValueError as exc:
        raise StorageError('storage.remote_effort_artifact_invalid') from exc
    if not isinstance(outcome, dict):
        raise StorageError('storage.remote_effort_artifact_invalid')
    if (outcome.get('status') != 'succeeded' or outcome.get('handoff') != {
            key: body.get(key) for key in ('base_commit', 'branch', 'head_commit')}):
        raise StorageError('storage.remote_effort_handoff_mismatch')
    return validate_outcome(run, outcome)


def execution_effort(graph, run):
    """Read exact returned configuration; legacy or absent evidence is unknown."""
    if graph.require(run.id).digest != run.digest:
        raise StorageError('storage.remote_effort_origin_invalid')
    prepared = run.payload.get('prepared_candidate')
    if prepared is not None:
        if not isinstance(prepared, dict) or not isinstance(prepared.get('remote_run_id'), str):
            raise StorageError('storage.remote_effort_origin_invalid')
        origins = [node for _, node in graph.neighbors(run.id, edge_type='derived_from') if node.type == 'Run']
        if (len(origins) != 1 or origins[0].id != prepared['remote_run_id']
                or origins[0].provenance.get('mission') != run.provenance.get('mission')
                or origins[0].payload.get('engine') != run.payload.get('engine')):
            raise StorageError('storage.remote_effort_origin_invalid')
        run = origins[0]
    if run.payload.get('execution_host', 'local') == 'local':
        raise StorageError('storage.remote_effort_origin_invalid')
    if run.payload.get('remote_execution_effort') is None:
        return None
    receipts = [node for _, node in graph.neighbors(run.id, edge_type='receipt_of', direction='in')
                if node.type == 'Receipt' and node.payload.get('effect') == RECEIPT_EFFECT]
    if not receipts:
        return None
    if len(receipts) != 1:
        raise StorageError('storage.remote_effort_receipt_ambiguous')
    receipt = receipts[0]
    if prepared is not None and (prepared.get('remote_host') != receipt.payload.get('host') or any(
            prepared.get(key) != receipt.payload.get(key) for key in ('base_commit', 'branch', 'head_commit'))):
        raise StorageError('storage.remote_effort_origin_invalid')
    return _verified_receipt_effort(graph, run, receipt, graph.blobs)


def _verified_receipt_effort(graph, run, receipt, blobs):
    with graph.database.read_snapshot(graph.scope) as conn:
        publisher = conn.execute("SELECT principal_id FROM journal WHERE workspace_id=%s AND project_id=%s "
            "AND stream=%s AND kind='graph.node_created'", (graph.scope.workspace, graph.project,
            'node:' + receipt.id)).fetchone()
    if publisher is None or receipt.provenance.get('creator') != str(publisher['principal_id']):
        raise StorageError('storage.remote_effort_receipt_mismatch')
    return _receipt_effort(run, receipt.payload, blobs)


def _artifacts(local_dir, blobs):
    artifacts = {}
    for name in FILES:
        path = Path(local_dir) / name
        if not path.is_file():
            continue
        data = path.read_bytes()[:MAX_BYTES]
        body = {"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}
        if blobs is not None:
            body["body_ref"] = blobs.put(data)
        artifacts[name] = body
    return artifacts


def returned(graph, run, handoff, local_dir, *, blobs=None):
    """The one Receipt for this remote Run's return; a repeat returns the recorded one."""
    identity = {key: handoff.get(key) for key in ("base_commit", "branch", "head_commit")}
    if run.type != "Run" or run.payload.get("execution_host", "local") == "local":
        raise StorageError("storage.remote_return_run_mismatch")
    if any(not isinstance(value, str) or not value for value in identity.values()):
        raise StorageError("storage.remote_return_handoff_invalid")
    with graph.transaction() as tx:
        if tx.require(run.id).digest != run.digest:
            raise StorageError('storage.remote_effort_origin_invalid')
        prior = [node for _, node in tx.neighbors(run.id, edge_type="receipt_of", direction="in")
                 if node.type == "Receipt" and node.payload.get("effect") == RECEIPT_EFFECT]
        if prior:
            if run.payload.get('remote_execution_effort') is not None:
                if len(prior) != 1 or any(prior[0].payload.get(key) != value for key, value in identity.items()):
                    raise StorageError('storage.remote_effort_receipt_mismatch')
                _verified_receipt_effort(graph, run, prior[0], blobs)
            return prior[0]
        artifacts = _artifacts(local_dir, blobs)
        if run.payload.get('remote_execution_effort') is not None:
            # Validate the exact bytes that will be retained by the Receipt.
            _receipt_effort(run, {'run': run.id, 'host': run.payload.get('execution_host'),
                **identity, 'artifacts': artifacts}, blobs)
        receipt = tx.put_node("Receipt", {
            "effect": RECEIPT_EFFECT, "run": run.id, "host": run.payload.get("execution_host"),
            **identity, "artifacts": artifacts,
        }, {"creator": str(graph.scope.principal), "mission": run.provenance.get("mission")})
        tx.put_edge(receipt.id, run.id, "receipt_of")
        return receipt


def record(service, run, handoff, local_dir):
    """Record a remote Run's return on the native store; the legacy graph records nothing here."""
    if service._native_reconcile is None:
        return None
    persistence = service._native_reconcile.__self__
    return returned(service.graph, run, handoff, local_dir, blobs=persistence.blobs)
