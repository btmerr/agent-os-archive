"""Bound and retain the existing APNs diagnostic summary without credential material."""

from datetime import datetime, timezone
import re

from . import push_history


def validate(summary):
    from agentos.apns import _APNS_REASONS
    counts = ('attempted', 'succeeded', 'failed', 'unregistered')
    if (not isinstance(summary, dict) or set(summary) != {*counts, 'failures', 'ok'}
            or any(type(summary[key]) is not int or not 0 <= summary[key] <= 100 for key in counts)
            or type(summary['ok']) is not bool or not isinstance(summary['failures'], list)
            or len(summary['failures']) > 100):
        raise ValueError('storage.push_summary_invalid')
    for failure in summary['failures']:
        if (not isinstance(failure, dict) or set(failure) - {'device', 'status', 'reason', 'error'}
                or not re.fullmatch('[0-9a-f]{64}', str(failure.get('device', '')))
                or ('status' in failure and (type(failure['status']) is not int or not 100 <= failure['status'] <= 599))
                or ('reason' in failure and failure['reason'] not in _APNS_REASONS | {'Unknown', None})
                or ('error' in failure and not re.fullmatch('[A-Za-z][A-Za-z0-9_]{0,63}', str(failure['error'])))):
            raise ValueError('storage.push_summary_invalid')
    if (summary['succeeded'] + summary['failed'] != summary['attempted']
            or summary['unregistered'] > summary['failed'] or summary['ok'] != (summary['failed'] == 0)
            or len(summary['failures']) != summary['failed']):
        raise ValueError('storage.push_summary_invalid')


def record(tx, summary):
    from psycopg.types.json import Jsonb
    validate(summary)
    row = tx.conn.execute('INSERT INTO push_summaries VALUES(%s,%s,%s,%s,%s,0,'
        '(SELECT position FROM journal_heads WHERE workspace_id=%s)) '
        'ON CONFLICT(workspace_id,project_id,principal_id) DO UPDATE SET summary=EXCLUDED.summary,'
        'recorded_at=EXCLUDED.recorded_at,version=push_summaries.version+1 RETURNING *',
        (tx.scope.workspace, tx.project, tx.scope.principal, Jsonb(summary), datetime.now(timezone.utc).isoformat(), tx.scope.workspace)).fetchone()
    push_history.record(tx, row, 'summary')


def health(tx, current_epoch):
    rows = tx.conn.execute('SELECT environment,count(*) AS n FROM push_registrations WHERE workspace_id=%s '
        'AND project_id=%s AND principal_id=%s AND epoch=%s AND NOT removed GROUP BY environment',
        (tx.scope.workspace, tx.project, tx.scope.principal, current_epoch)).fetchall()
    last = tx.conn.execute('SELECT summary,recorded_at FROM push_summaries WHERE workspace_id=%s AND project_id=%s AND principal_id=%s',
                          (tx.scope.workspace, tx.project, tx.scope.principal)).fetchone()
    routing = 'none' if not rows else rows[0]['environment'] if len(rows) == 1 else 'mixed'
    return dict(registered_device_count=sum(row['n'] for row in rows), environment=routing,
                last_send={**last['summary'], 'recorded_at': last['recorded_at']} if last else None)
