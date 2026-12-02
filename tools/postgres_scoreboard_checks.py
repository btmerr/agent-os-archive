"""Native scoreboard reads serve a background report with its age."""

import json
from unittest.mock import patch

from agentos.storage import scoreboard_report
from tests.support import wait_until


def checks(get, token, service):
    observer = service.graph.database.scoreboard_observations
    status, body = get(token, '/scoreboard')
    payload = json.loads(body)
    assert status == 503 and payload['error'] == 'scoreboard_pending', (status, payload)
    assert payload['observation']['state'] == 'warming', payload
    assert wait_until(lambda: get(token, '/scoreboard')[0] == 200, timeout=120)
    # A ready report is served from memory without recomputation.
    with patch.object(scoreboard_report, 'compute_native', side_effect=AssertionError('recomputed in request')):
        status, body = get(token, '/scoreboard')
    report = json.loads(body)
    assert status == 200 and 'totals' in report, (status, report)
    observation = report['observation']
    assert observation['state'] == 'ready' and not observation['stale'] and observation['error'] is None, observation
    # A failed refresh keeps the last good report and names the failure.
    with patch.object(scoreboard_report, 'REFRESH_SECONDS', 0), \
            patch.object(scoreboard_report, 'compute_native', side_effect=RuntimeError('fixture refresh failure')):
        assert get(token, '/scoreboard')[0] == 200
        assert wait_until(lambda: not observer.thread.is_alive(), timeout=10)
        status, body = get(token, '/scoreboard')
    kept = json.loads(body)
    assert status == 200 and kept['totals'] == report['totals'], (status, kept)
    assert kept['observation']['error']['code'] == 'fixture refresh failure', kept['observation']
    return dict(scoreboard_warming=True, scoreboard_cached=True, scoreboard_failure_keeps_report=True)
