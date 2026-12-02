"""Capture closed development databases and host artifacts during maintenance."""

import argparse
from contextlib import closing, ExitStack
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentos.storage.native_backup import write_json, sync_directories
from agentos.storage.host_inventory import capture as capture_host, verify as verify_host
from tools.postgres_development_artifacts import capture as capture_indexes

DATABASES = ('graph.sqlite3', 'operational.db', 'agent-api-idempotency.sqlite3')


def closed(state, *, own_readers=False):
    commands = (['lsof', '-nP', '-t', '-iTCP:4747', '-sTCP:LISTEN'],
                ['lsof', '-nP', '-t', *[str(state / name) for name in DATABASES]])
    for index, command in enumerate(commands):
        result = subprocess.run(command, capture_output=True, text=True, timeout=10)
        pids = set(result.stdout.split())
        if own_readers and index == 1:
            pids.discard(str(os.getpid()))
        if result.returncode not in (0, 1) or pids or result.stderr.strip():
            raise RuntimeError('maintenance.snapshot_requires_stopped_service_and_closed_databases')


def metadata(state):
    result = {}
    for name in DATABASES:
        for suffix in ('', '-wal'):
            path = state / (name + suffix)
            result[name + suffix] = None if not path.exists() else (path.stat().st_size, path.stat().st_mtime_ns)
    return result


def capture(state):
    state = state.resolve()
    closed(state)
    # Hold all three read snapshots through artifact capture. Closing a final
    # WAL reader can clean up sidecars; that must happen after this comparison.
    with ExitStack() as stack:
        sources = {}
        for name in DATABASES:
            source = stack.enter_context(closing(sqlite3.connect((state / name).as_uri() + '?mode=ro', uri=True)))
            source.execute('BEGIN')
            source.execute('SELECT count(*) FROM sqlite_master').fetchone()
            sources[name] = source
        return capture_closed(state, sources)


def capture_closed(state, sources):
    before = metadata(state)
    target = Path(tempfile.mkdtemp(prefix='agentos-maintenance-', dir='/private/tmp'))
    started = time.monotonic()
    manifest = {'schema': 'agentos.maintenance-snapshot.v1', 'source': str(state), 'complete': False,
                'source_database_metadata': before}
    write_json(target / 'incomplete.json', manifest)
    for name in DATABASES:
        with closing(sqlite3.connect(target / name)) as destination:
            sources[name].backup(destination)
            destination.execute('PRAGMA journal_mode=DELETE')
            assert destination.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
        (target / name).chmod(0o600)
    indexes = capture_indexes(state, target / 'prompt-indexes')
    inventory = capture_host(state, target / 'host')
    files, symlinks = inventory['files'], inventory['symlinks_not_followed']
    write_json(target / 'host-inventory.json', inventory)
    coverage = verify_host(target / 'host', inventory)
    closed(state, own_readers=True)
    if metadata(state) != before:
        write_json(target / 'changed-source.json', {'before': before, 'after': metadata(state)})
        raise RuntimeError('maintenance.snapshot_source_changed')
    manifest.update(complete=True, source_database_metadata=before, files=files,
        symlinks_not_followed=symlinks, prompt_indexes=indexes, service_stopped=True,
        host_coverage=coverage,
        seconds=round(time.monotonic() - started, 1))
    write_json(target / 'manifest.json', manifest)
    (target / 'incomplete.json').unlink()
    sync_directories(target)
    return {'snapshot': str(target), 'closed_databases': len(DATABASES), 'host_files': len(files),
        'host_bytes': sum(item['bytes'] for item in files.values()), 'symlinks_not_followed': len(symlinks),
        'host_coverage': coverage,
        'prompt_indexes': indexes, 'seconds': manifest['seconds'], 'source_unchanged': True}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--state-root', type=Path, required=True)
    print(json.dumps(capture(parser.parse_args().state_root), indent=2))
