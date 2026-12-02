#!/usr/bin/env python3
"""Move a final recovery checkpoint to the Linux core as a delta against a seed.

The seed is an earlier sealed checkpoint already unpacked on the core
volume (for example /data/seed/checkpoint). Only files whose sha256 the
seed does not hold travel at cutover.

    tools/checkpoint_delta.py plan  --checkpoint NEW --seed SEED_INDEX [--rate-mb 3.5]
    tools/checkpoint_delta.py pack  --checkpoint NEW --seed SEED_INDEX --output DELTA.tar \
        [--basis LOCAL_SEED_CHECKPOINT]
    tools/checkpoint_delta.py assemble --seed /data/seed/checkpoint \
        --delta /data/seed/delta.tar --target /data/restore/checkpoint

SEED_INDEX is a directory holding the seed's manifest.json,
host-inventory.json and repositories.json (fetched from the core), or the
seed checkpoint itself. ``plan`` and ``pack`` run on the Mac that exported
the final checkpoint. With --basis (the seed checkpoint as exported, still
on the Mac), a changed file of 1 MiB or more travels as a binary delta
against the seed file at the same path; this is what makes rewritten git
bundles and the database dump small. ``assemble`` runs on the core: it
hard-links unchanged files from the seed, unpacks the delta, runs the
checkpoint verify and only then renames the result to the target. Any failure leaves nothing at the
target. It never places the sole-writer declaration.
"""
from __future__ import annotations

import sys

# Run as a script, Python puts tools/ first on sys.path, where tools/operator.py
# shadows the standard library's operator module; on the core's Debian Python
# 3.13 the next stdlib import then fails before main() runs. Drop that entry
# before importing anything else (sys is built in and imports nothing).
if sys.path and sys.path[0].rstrip('/').endswith('/tools'):
    del sys.path[0]

import argparse  # noqa: E402
import json  # noqa: E402
from pathlib import Path  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentos.storage import checkpoint_delta  # noqa: E402
from agentos.storage.database import StorageError  # noqa: E402


def _summary(result, rate_mb):
    shown = {key: value for key, value in result.items() if key != 'send'}
    shown['send_files'] = len(result['send'])
    rate = rate_mb * 1_000_000
    shown['full_upload_seconds'] = round(result['full_bytes'] / rate)
    shown['delta_upload_seconds'] = round(result.get('tar_bytes', result['delta_bytes']) / rate)
    return shown


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest='command', required=True)
    for name in ('plan', 'pack'):
        command = sub.add_parser(name)
        command.add_argument('--checkpoint', type=Path, required=True, help='final sealed checkpoint')
        command.add_argument('--seed', type=Path, required=True, help='seed checkpoint or its three index files')
        command.add_argument('--rate-mb', type=float, default=3.5, help='uplink MB/s for the time estimate')
    sub.choices['pack'].add_argument('--output', type=Path, required=True, help='delta tar to write (must not exist)')
    sub.choices['pack'].add_argument('--basis', type=Path, help='local byte-identical copy of the seed checkpoint')
    sub.choices['pack'].add_argument('--workers', type=int, default=8, help='parallel binary delta workers')
    assemble = sub.add_parser('assemble')
    assemble.add_argument('--seed', type=Path, required=True, help='seed checkpoint on this volume')
    assemble.add_argument('--delta', type=Path, required=True, help='delta tar written by pack')
    assemble.add_argument('--target', type=Path, required=True, help='checkpoint directory to create')
    args = parser.parse_args(argv)
    try:
        if args.command == 'plan':
            result = _summary(checkpoint_delta.plan(args.checkpoint, args.seed), args.rate_mb)
        elif args.command == 'pack':
            result = _summary(checkpoint_delta.pack(args.checkpoint, args.seed, args.output,
                                                    basis=args.basis, workers=args.workers), args.rate_mb)
        else:
            result = checkpoint_delta.assemble(args.seed, args.delta, args.target)
    except StorageError as exc:
        print(json.dumps({'ok': False, 'error': str(exc)}, indent=2))
        return 1
    print(json.dumps({'ok': True, **result}, indent=2, sort_keys=True))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
