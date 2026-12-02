"""Configured advisory observation windows, independent of execution authority."""

from . import policy
import json
import math
import os
from pathlib import Path
import tempfile


def idle_window_seconds():
    return float(policy.get_int('detectors.wedged_idle_window_seconds'))


def idle_windows():
    return policy.get_int('detectors.wedged_idle_windows')


def idle_sample(registry, run, handle, cpu_sampler):
    from .streamview import turn_open
    if turn_open(handle.paths.stdout, str(run.payload.get('engine') or '')) is True:
        return None
    interval, threshold = idle_window_seconds(), idle_windows()
    try:
        output_bytes = handle.paths.stdout.stat().st_size
    except OSError:
        output_bytes = None
    cpu_sample = cpu_sampler(handle.supervisor_pid)
    sample = registry.sample_wedged_idle(
        run.id, output_bytes=output_bytes,
        cpu_seconds=cpu_sample[1] if cpu_sample is not None else None,
        min_interval_seconds=interval, threshold=threshold,
        history_limit=max(6, threshold))
    return sample, output_bytes, interval, threshold


def confirm_silent_park(state_dir, commit, active, now):
    """Require elapsed grace and distinct ticks for one commit; reset on recovery."""
    if type(now) not in (int, float) or not math.isfinite(now):
        raise ValueError('detector.invalid_time')
    root = Path(state_dir)
    path = root / 'silent-park-episode.json'
    if not active:
        path.unlink(missing_ok=True)
        return False
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, 'rb') as stream:
            data = stream.read(4097)
        prior = json.loads(data) if len(data) <= 4096 else {}
        if not isinstance(prior, dict):
            prior = {}
    except (OSError, ValueError):
        prior = {}
    same = (prior.get('commit') == commit and type(prior.get('first_seen')) in (int, float)
            and type(prior.get('last_seen')) in (int, float) and type(prior.get('ticks')) is int
            and prior['first_seen'] <= prior['last_seen'] <= now)
    record = ({**prior, 'last_seen': now, 'ticks': prior['ticks'] + int(now > prior['last_seen'])}
              if same else {'commit': commit, 'first_seen': now, 'last_seen': now, 'ticks': 1})
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', dir=root, prefix='.silent-park-', delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(record, stream)
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return (now - record['first_seen'] >= policy.get_int('detectors.silent_park_grace_seconds')
            and record['ticks'] >= policy.get_int('detectors.silent_park_ticks'))
