"""Publish fixed static assets to an owner-configured existing local destination."""

import fcntl
import hashlib
import os
from pathlib import Path
import re
import subprocess
import tempfile
from urllib.parse import urlsplit
from urllib.request import urlopen

from .errors import ServiceError
from .ids import utc_now


def validate_target(target):
    root = Path(target['directory'])
    url = urlsplit(target['url'])
    files = target['files']
    work_url = urlsplit(target.get('work_url', target['url']))
    if (not root.is_absolute() or not root.is_dir() or root.resolve() != root
            or url.scheme not in ('http', 'https') or not url.netloc or url.username
            or url.password or url.query or url.fragment or not target['url'].endswith('/')
            or work_url.scheme not in ('http', 'https') or not work_url.netloc or work_url.username or work_url.password or work_url.fragment
            or not isinstance(files, list) or not files or len(files) > 64
            or len(set(files)) != len(files) or 'index.html' not in files
            or any(not isinstance(f, str) or not re.fullmatch(r'[\w.-]+\.(?:html|css|mjs|js|json|png|jpg|svg|ico|woff2)', f)
                   or (root / f).is_symlink() for f in files)):
        raise ValueError('Invalid static publication destination or asset list')


def git(root, *args):
    return subprocess.check_output(['git', '-C', root, *args], stderr=subprocess.PIPE, timeout=30)


def atomic_file(path, data):
    fd, temporary = tempfile.mkstemp(prefix='.agentos-publish-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, 0o644)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def publish(service, detail, target, *, actor):
    validate_target(target)
    mission_id, run_id = detail['mission_id'], detail['run_id']
    repository = detail['mission']['repository']
    root = str(Path(repository['root']).resolve())
    lock_path = Path(service.state_root) / ('publication-' + hashlib.sha256(root.encode()).hexdigest()[:24] + '.lock')
    with lock_path.open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        current = service.show(mission_id)
        if current['state'] != 'MERGED' or current['run_id'] != run_id:
            raise ServiceError('delivery.result_changed', 'Only the current merged result can be published.')
        receipt = service._receipt_for(run_id, 'merge')
        sha = str(receipt.payload.get('sha') or '') if receipt else ''
        if not re.fullmatch('[0-9a-f]{40}', sha):
            raise ServiceError('delivery.merge_receipt_required', 'A recorded merge is required.')
        remote = git(root, 'ls-remote', 'origin', 'refs/heads/' + repository['base_branch']).decode().split()
        if not remote or remote[0] != sha:
            raise ServiceError('delivery.newer_revision', 'The repository changed after this merge. Publish its current reviewed result instead.')
        git(root, 'fetch', 'origin', repository['base_branch'])
        blobs = {}
        for name in target['files']:
            entry = git(root, 'ls-tree', sha, '--', name).decode().split()
            if len(entry) != 4 or entry[0] not in ('100644', '100755') or entry[1] != 'blob':
                raise ServiceError('delivery.asset_invalid', name)
            blobs[name] = git(root, 'show', sha + ':' + name)
            if len(blobs[name]) > 10 * 1024 * 1024:
                raise ServiceError('delivery.asset_too_large', name)
        destination = Path(target['directory'])
        # Fixed assets first, HTML last. No shell commands or candidate settings
        # are executed; unrelated files in the existing destination are retained.
        for name in sorted(blobs, key=lambda value: value == 'index.html'):
            validate_target(target)
            atomic_file(destination / name, blobs[name])
        hashes = {}
        for name, data in blobs.items():
            with urlopen(target['url'] + name, timeout=15) as response:
                observed = response.read(len(data) + 1)
            if observed != data:
                raise ServiceError('delivery.observation_failed', 'Published bytes did not match the merge: ' + name)
            hashes[name] = hashlib.sha256(data).hexdigest()
        # Receipt is only recorded after the exact served bytes are observed.
        # On failure, publication remains unconfirmed and the same action is retryable.
        with service.graph.lock, service.graph.transaction():
            prior = service._receipt_for(run_id, 'deploy')
            if prior and prior.payload.get('deployed_commit') == sha and prior.payload.get('url') == target['url']:
                return {'published': True, 'receipt_id': prior.id, 'already_recorded': True}
            node = service.graph.put_node('Receipt', {'effect': 'deploy', 'run': run_id,
                'mission_id': mission_id, 'deployed_commit': sha, 'merge_receipt': receipt.id,
                'url': target['url'], 'files': hashes, 'observed_at': utc_now(),
                'observer': 'agentos-static-publication', 'delegated_by': actor}, {'creator': 'agentos'})
            service.graph.put_edge(node.id, run_id, 'receipt_of')
        return {'published': True, 'receipt_id': node.id, 'url': target['url'], 'commit': sha}
