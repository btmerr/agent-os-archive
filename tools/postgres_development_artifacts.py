"""Capture indexed development prompt artifacts without modifying live stores."""

import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentos.storage.artifact_source import snapshot, read_file, decode


def capture(state_root, destination):
    destination.mkdir(mode=0o700)
    indexes = [state_root / 'artifacts.db']
    for directory in ('runs', 'oracle-streams'):
        indexes.extend(sorted((state_root / directory).glob('*/artifacts.db')))
    sources = []
    for original in indexes:
        if not original.is_file():
            continue
        if original.is_symlink():
            raise ValueError('rehearsal.artifact_index_symlink')
        name = original.parent.relative_to(state_root).as_posix()
        target = destination / str(len(sources))
        target.mkdir(mode=0o700)
        with closing(sqlite3.connect(original.as_uri() + '?mode=ro', uri=True)) as source, \
                closing(sqlite3.connect(target / 'artifacts.db')) as copy:
            source.backup(copy)
            copy.execute('PRAGMA journal_mode=DELETE')
        (target / 'artifacts.db').chmod(0o600)
        with snapshot(target) as (_, rows):
            for row in rows:
                digest = row['digest'].removeprefix('sha256:')
                parts = ('artifacts', digest[:2], digest)
                compressed = read_file(original.parent, parts)
                decode(row, compressed)
                artifact = target.joinpath(*parts)
                artifact.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                artifact.write_bytes(compressed)
                artifact.chmod(0o600)
        sources.append({'name': name, 'directory': target.name, 'rows': len(rows)})
    manifest = {'schema': 'agentos.development-artifact-sources.v1', 'sources': sources}
    (destination / 'sources.json').write_text(json.dumps(manifest, indent=2))
    (destination / 'sources.json').chmod(0o600)
    return {'indexes': len(sources), 'rows': sum(source['rows'] for source in sources)}


def mappings(root, project):
    manifest = json.loads(read_file(root, ('sources.json',)))
    if manifest.get('schema') != 'agentos.development-artifact-sources.v1':
        raise ValueError('rehearsal.artifact_manifest_invalid')
    result = {}
    for source in manifest['sources']:
        directory = source['directory']
        if not isinstance(directory, str) or not directory.isascii() or not directory.isdecimal() or source['name'] in result:
            raise ValueError('rehearsal.artifact_manifest_invalid')
        selected = root / directory
        with snapshot(selected) as (_, rows):
            if len(rows) != source['rows']:
                raise ValueError('rehearsal.artifact_manifest_changed')
            result[source['name']] = {'root': selected, 'projects': {row['digest']: project for row in rows}}
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--state-root', type=Path, required=True)
    parser.add_argument('--destination', type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(capture(args.state_root.resolve(), args.destination.resolve())))
