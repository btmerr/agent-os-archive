"""Bounded native projections for the existing planning-job API."""

import time
from pathlib import Path

from agentos.oracle.jobs import _META_DISPLAY_KEYS, PERMANENT_FAILURE_RETENTION_SECONDS
from .database import require_project


def timestamp(value):
    return value.timestamp() if value is not None else None


def attempt(row, blobs, stream_root=None):
    error = blobs.read_json(row['error_ref']) if row['error_ref'] else None
    view = dict(attempt=row['attempt'], status=row['status'], started_at=timestamp(row['started_at']),
        finished_at=timestamp(row['finished_at']), error=dict(code=row['error_code'], detail=error or '') if row['error_code'] else None,
        auto_retry=row['retry_kind'] == 'auto', retry_kind=row['retry_kind'],
        retry_reason=row['retry_reason'], retry_actor=row.get('retry_actor'), reasoning_effort=row['reasoning_effort'],
        **({'stream_ref': row['stream_ref']} if row['stream_ref'] is not None else {}))
    if stream_root is not None and row['status'] == 'error':
        view['stream_path'] = str(stream_root / f"{row['job_id']}-{row['attempt']}.jsonl")
    return view


class JobViews:
    def __init__(self, graph, blobs, *, stream_root=None):
        self.graph, self.blobs = graph, blobs
        self.stream_root = Path(stream_root).absolute() if stream_root is not None else None

    def read(self, job_id=None, *, after_attempt=0, after_recovery=0):
        if any(type(value) is not int or not 0 <= value < 2**63 for value in (after_attempt, after_recovery)):
            raise ValueError('storage.invalid_page_size')
        graph = self.graph
        with graph.database.read_snapshot(graph.scope) as conn:
            require_project(conn, graph.scope, graph.project)
            rows = conn.execute("SELECT * FROM job_current WHERE workspace_id=%s AND project_id=%s AND "
                "(%s::text IS NULL OR id=%s) AND (%s::text IS NOT NULL OR (dismissed_at IS NULL AND NOT "
                "(status IN ('done','error') AND EXISTS(SELECT 1 FROM job_attempts a WHERE a.workspace_id=job_current.workspace_id "
                "AND a.job_id=job_current.id AND a.attempt=job_current.current_attempt AND a.finished_at<=to_timestamp(%s))))) "
                "ORDER BY accepted_at DESC,id DESC LIMIT 50",
                (graph.scope.workspace, graph.project, job_id, job_id, job_id, time.time() - PERMANENT_FAILURE_RETENTION_SECONDS)).fetchall()
            current = {row['job_id']: row for row in conn.execute(
                'SELECT a.* FROM job_attempts a JOIN unnest(%s::text[],%s::integer[]) wanted(id,attempt) '
                'ON wanted.id=a.job_id AND wanted.attempt=a.attempt '
                'WHERE a.workspace_id=%s AND a.project_id=%s',
                ([row['id'] for row in rows], [row['current_attempt'] for row in rows],
                 graph.scope.workspace, graph.project)).fetchall()} if rows else {}
            history, recoveries = [], []
            if job_id is not None and rows:
                history = conn.execute('SELECT * FROM job_attempts WHERE workspace_id=%s AND job_id=%s '
                    'AND attempt>%s ORDER BY attempt LIMIT 51',
                    (graph.scope.workspace, job_id, after_attempt)).fetchall()
                recoveries = conn.execute('SELECT attempt,retry_class,trigger_ref,reserved_at,source_position FROM job_recoveries '
                    'WHERE workspace_id=%s AND project_id=%s AND job_id=%s AND source_position>%s ORDER BY source_position LIMIT 51',
                    (graph.scope.workspace, graph.project, job_id, after_recovery)).fetchall()
            selected = list(current.values()) + history
            if selected:
                actors = {(item['id'], item['attempt']): item['retry_actor'] for item in conn.execute(
                    "SELECT wanted.id,wanted.attempt,(SELECT convert_from(e.body,'UTF8')::jsonb "
                    "#>> '{payload,detail,retry_actor}' FROM journal e WHERE e.workspace_id=%s AND e.project_id=%s "
                    "AND e.stream='job:'||wanted.id AND e.kind='job.retried' "
                    "AND (convert_from(e.body,'UTF8')::jsonb #>> '{payload,attempt}')::integer=wanted.attempt "
                    "ORDER BY e.version LIMIT 1) AS retry_actor FROM unnest(%s::text[],%s::integer[]) wanted(id,attempt)",
                    (graph.scope.workspace, graph.project, [item['job_id'] for item in selected],
                     [item['attempt'] for item in selected])).fetchall()}
                for item in selected:
                    item['retry_actor'] = actors.get((item['job_id'], item['attempt']))
        # Blob verification/decoding and stream formatting hold no pooled
        # transaction or principal/membership share lock.
        result = [self._view(row, current[row['id']], history, recoveries, detail=job_id is not None,
                            after_attempt=after_attempt, after_recovery=after_recovery) for row in rows]
        return (result[0] if result else None) if job_id is not None else result

    def _view(self, row, selected, history, recoveries, *, detail, after_attempt, after_recovery):
        active = attempt(selected, self.blobs, self.stream_root)
        accepted = timestamp(row['accepted_at'])
        view = dict(job_id=row['id'], kind=row['kind'], status=row['status'], attempt=row['current_attempt'],
            accepted_at=accepted, started_at=active['started_at'], finished_at=active['finished_at'],
            dismissed_at=timestamp(row['dismissed_at']), elapsed_seconds=int(max(0,
                (active['finished_at'] or time.time()) - (active['started_at'] or accepted))),
            meta={key: row['meta'][key] for key in _META_DISPLAY_KEYS if key in row['meta']},
            association=dict(type=row['association_type'], id=row['association_id']) if row['association_id'] else None,
            error=active['error'], version=row['version'],
            reconciliation_required=(active['error'] or {}).get('code') == 'worker_outcome_unknown')
        view.update({key: active[key] for key in ('auto_retry', 'retry_kind', 'retry_reason', 'retry_actor')})
        if 'stream_path' in active:
            view['stream_path'] = active['stream_path']
        if row['refresh_from_commit'] and row['refresh_to_commit']:
            view['canonical_refresh'] = dict(from_commit=row['refresh_from_commit'], to_commit=row['refresh_to_commit'])
        if row['kind'] == 'land':
            from .landing_continuation import schedule
            value = self.blobs.read_json(row['result_ref']) if row['result_ref'] else {}
            waiting = schedule(selected['retry_reason'])
            completed = row['status'] == 'done' and value.get('merged') is True
            view['outcome'] = {'required': 'merged', 'satisfied': completed,
                               'mission_id': row['association_id']}
            view['follow_through'] = (waiting if row['status'] == 'queued' and waiting else
                value.get('continuation') or {'state': 'complete' if completed else
                    'reconciling' if view['reconciliation_required'] else
                    'blocked' if row['status'] in ('done', 'error') else row['status'],
                    'next_action': None if completed else 'reconcile' if view['reconciliation_required'] else
                    'owner_decision' if row['status'] in ('done', 'error') else 'land',
                    'reason': value.get('reason') or (active['error'] or {}).get('code')})
            if value.get('blocker'):
                view['follow_through']['blocker'] = value['blocker']
        if detail:
            rows = history
            view.update(request=self.blobs.read_json(row['request_ref']),
                result=self.blobs.read_json(row['result_ref']) if row['result_ref'] else None,
                attempts=[attempt(item, self.blobs, self.stream_root) for item in rows[:50]],
                next_attempt=rows[49]['attempt'] if len(rows) > 50 else None,
                automatic_retries=[dict(attempt=item['attempt'], retry_class=item['retry_class'],
                    trigger=self.blobs.read_json(item['trigger_ref']), retried_at=timestamp(item['reserved_at'])) for item in recoveries[:50]],
                next_recovery=recoveries[49]['source_position'] if len(recoveries) > 50 else None)
            if len(rows) > 50 or len(recoveries) > 50:
                view['_continuation'] = [rows[min(len(rows), 50)-1]['attempt'] if rows else after_attempt,
                    recoveries[min(len(recoveries), 50)-1]['source_position'] if recoveries else after_recovery]
            if view['result'] is not None:
                view['view'] = view['result']
        if selected['stream_ref'] is not None:
            view['stream_ref'] = selected['stream_ref']
            if row['status'] == 'running':
                from agentos.streamview import render_events, TAIL_BYTES
                body = self.blobs.read(selected['stream_ref'])
                view['events'] = render_events(body[-TAIL_BYTES:].decode('utf-8', errors='replace'),
                    engine=str(row['meta'].get('engine', 'codex')), limit=8)
        return view
