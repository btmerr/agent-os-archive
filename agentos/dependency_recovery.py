"""Read-only proof for retrying a legacy pnpm cache-placement failure.

The old checkout is retained. A retry starts at the already-approved base
under the corrected runtime; no cache exemption or source permission changes.
"""

import hashlib
import json
from dataclasses import replace
import subprocess
from pathlib import Path

from .runner.executor import VERSION, git


def proof(run, mission, blocked_reason):
    if (run.get('dependency_runtime_version', 0) != 0
            or run.get('execution_host', 'local') != 'local'
            or not str(blocked_reason).startswith('writable-path violation: writable_paths.violation:.pnpm-store/')):
        return None
    from .overseer import path_allowed
    try:
        allocation = run['allocation']
        root = Path(allocation['worktree_path'])
        repository = mission['repository']
        if (not root.is_absolute() or root.is_symlink() or not root.is_dir()
                or allocation['base_commit'] != repository['base_commit']
                or allocation['repository_root'] != repository['root']):
            return None
        if git(root, 'rev-parse', 'HEAD').decode().strip() != repository['base_commit']:
            return None  # Never throw away a committed candidate through this path.
        tracked = set(filter(None, git(root, 'ls-files', '-z').decode().split('\0')))
        modified = set(filter(None, git(root, 'diff', '--name-only', '-z', 'HEAD').decode().split('\0')))
        untracked = set(filter(None, git(root, 'ls-files', '--others', '--exclude-standard', '-z').decode().split('\0')))
        outside = sorted(p for p in modified | untracked if not path_allowed(p, mission['writable_paths']))
        if not outside:
            return None
        for name in outside:
            path = root / name
            if (not name.startswith('.pnpm-store/') or name in tracked
                    or not path.is_file() or path.is_symlink()
                    or not path.resolve().is_relative_to(root.resolve() / '.pnpm-store')
                    or any(parent.is_symlink() for parent in path.parents if parent != root and root in parent.parents)):
                return None
        return {'kind': 'dependency_cache_placement', 'prior_runtime_version': 0,
            'runtime_version': VERSION, 'cache_file_count': len(outside),
            'paths_digest': hashlib.sha256('\0'.join(outside).encode()).hexdigest(),
            'approved_base': repository['base_commit'], 'retained_worktree': str(root)}
    except (KeyError, OSError, ValueError, TypeError, subprocess.CalledProcessError):
        return None


def restrict_unchanged(eligibility, run, service):
    if eligibility.retry_run != 'eligible' or run.get('dependency_runtime_version') != VERSION:
        return eligibility
    from .brain_recovery import _safe_read_run_file
    raw = _safe_read_run_file(str(run.get('run_dir', '')), 'dependency-control/preparation.json', state_root=service.state_root)
    try:
        failed = json.loads(raw or '{}').get('status') == 'failed'
    except (ValueError, AttributeError):
        failed = True
    if not failed:
        return eligibility
    return replace(eligibility, recommended_action=None, retry_run='ineligible',
        rejection_code='retry.dependency_preparation_unchanged',
        reason='Managed dependency preparation failed before execution. Inspect its recorded error and repair the dependency setup before retrying.')
