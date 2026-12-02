"""Close automatic backlog Ideas once their reason is gone; page when a source piles up.

Every code path that creates Ideas is listed in SOURCES with what closes
them. tests/test_backlog_closers.py fails when a creator is missing, so a
producer cannot ship without naming its closer. Owner feedback 2026-11-26:
the end-to-end check and the slowdown monitor left 93 open Ideas that
nothing would ever remove.

The system health sweep calls ``sweep`` at most once an hour, over every
project the core's principal may write: the end-to-end check queues its
Ideas in the trial repository's project, not Agent OS's own (2026-11-26:
the first live pass saw none of its 51 stubs).

* An ``e2e-check`` Idea untouched for CHECK_IDEA_SECONDS has outlived its
  check run (RUN_LIMIT_SECONDS in tools/e2e_check.py is 90 minutes). The
  check's own clean-up covers only the endings it knows; this closes the
  rest (a restart mid-run, a skipped run, a lost state file).
* Slowdown Ideas close in agentos/slowdown_ideas.py (``close_quiet``),
  which also reopens them when the statement slows again.

A retirement refused because planning or a Build is active is left for a
later pass. ``growth`` pages once a day when, on two passes in a row, an
automatic source holds more than SOURCE_LIMIT open Ideas or a closer-backed
source keeps an Idea past its window: either means a closer is missing or
broken.
"""

import json
import time
from pathlib import Path

from .errors import ServiceError

ACTOR = 'agentos:backlog-closers'
STATE = 'backlog-closers.json'
INTERVAL_SECONDS = 3600
CHECK_TAG = 'e2e-check'
CHECK_IDEA_SECONDS = 3 * 3600
CLOSE_LIMIT = 50
# A pass stops retiring once it has run this long, so a slow retirement can
# never hold the health sweep for long; the next pass continues.
PASS_SECONDS = 120
SOURCE_LIMIT = 25
CONDITION = 'backlog_growth'

#: Every file that creates a new Idea, and what closes it. "owner" means a
#: person, or the Brain working an owner goal, decides when the work ends.
#: Lifecycle writers append revisions of an existing Idea, not new ones.
SOURCES = {
    'agentos/slowdown_ideas.py': 'slowdown_ideas.close_quiet: retired after 12 h with no slow '
                                 'observation, reopened when the statement slows again',
    'tools/e2e_check.py': 'backlog_closers.sweep: an e2e-check Idea untouched for 3 h',
    'agentos/deslop.py': 'capped by deslop.max_open_ideas; planning or the owner retires each',
    'agentos/idea_settlement.py': "owner: a merged Build's follow-up is new work",
    'agentos/brain.py': 'owner: gate-repair work, one per verdict digest',
    'agentos/brain_delegation.py': 'owner: Brain work for an owner goal',
    'agentos/project_plan.py': 'owner: a project and its children',
    'agentos/backlog.py': "owner: imported from the owner's backlog file",
    'agentos/work_product.py': 'owner: created in Work',
    'agentos/server.py': 'owner: POST /backlog',
    'agentos/service.py': 'owner: the queue_idea API',
    'agentos/oracle/planner.py': 'planning record: the origin Idea of directly planned work or an owner '
                                 'spec; never queued, its Conversation and Build carry the work',
    'agentos/program_contract.py': 'planning record: a program contract revision; never queued',
    'agentos/storage/maintenance.py': 'lifecycle: re-queues an Idea whose planning claim was orphaned',
    'agentos/idea_queue.py': 'lifecycle: revisions and retirements of an existing Idea',
    'agentos/storage/planning_reconciliation.py': 'lifecycle: re-queues an existing Idea',
    'agentos/storage/idea_planning_claims.py': 'lifecycle: claims and re-queues an existing Idea',
    'agentos/storage/queued_planning.py': 'lifecycle: re-queues an existing Idea',
    'agentos/storage/groom_auto_retire.py': 'lifecycle: retires an existing Idea',
}

#: Tags whose Ideas a machine creates, with the window after which an open
#: one means its closer failed (None: bounded only by SOURCE_LIMIT).
AUTOMATIC_TAGS = {CHECK_TAG: CHECK_IDEA_SECONDS + 2 * INTERVAL_SECONDS,
                  'slowdown': 12 * 3600 + 2 * INTERVAL_SECONDS,
                  'deslop': None, 'follow-up': None, 'brain-gate-repair': None, 'brain-derived': None}

# Unsuperseded Idea heads, from the status index, with their age.
HEADS = ("SELECT n.id,coalesce(n.query_payload,convert_from(n.payload,'UTF8')::jsonb) AS p,"
         "extract(epoch FROM n.created_at::timestamptz) AS at FROM graph_nodes n "
         "WHERE n.workspace_id=%s AND n.project_id=%s AND n.type='Idea' AND {status} "
         "AND NOT EXISTS (SELECT 1 FROM graph_edges e WHERE e.workspace_id=n.workspace_id "
         "AND e.project_id=n.project_id AND e.dst=n.id AND e.kind='asserted' AND e.type='supersedes')")
OPEN = "n.query_status IN (md5('queued'),md5('planning'))"


def open_heads(graph):
    """Open (queued or planning) Idea heads with the age of their newest revision."""
    from .storage.database import require_project
    with graph.database.read_snapshot(graph.scope) as conn:
        require_project(conn, graph.scope, graph.project)
        rows = conn.execute(HEADS.format(status=OPEN), (graph.scope.workspace, graph.project)).fetchall()
    return [dict(id=row['id'], payload=row['p'] if isinstance(row['p'], dict) else {}, at=float(row['at']))
            for row in rows]


def project_graphs(graph):
    """The given graph, then one per other project its principal may write."""
    from .storage.project_graph import ProjectGraph
    from .storage.query_documents import read_scope
    with read_scope(graph) as conn:
        rows = conn.execute("SELECT project_id FROM memberships WHERE workspace_id=%s AND principal_id=%s "
                            "AND role IN ('writer','owner') ORDER BY project_id",
                            (graph.scope.workspace, graph.scope.principal)).fetchall()
    return [graph, *(ProjectGraph(graph.database, graph.scope, row['project_id']) for row in rows
                     if str(row['project_id']) != str(graph.project))]


def _tags(payload):
    tags = payload.get('tags')
    return [tag for tag in tags if isinstance(tag, str)] if isinstance(tags, list) else []


def _retire(graph, idea_id, reason):
    """'retired', 'gone' when it was already retired, or 'busy' when work holds it."""
    from .storage.ideas import retire
    try:
        retire(graph, idea_id, reason, actor=ACTOR)
    except ServiceError as exc:
        return 'gone' if exc.code == 'idea.already_retired' else 'busy'
    return 'retired'


def close_stale(graph, now, *, clock=time.monotonic, started=None, held=None):
    """Retire end-to-end check Ideas that outlived their run, within CLOSE_LIMIT and PASS_SECONDS.

    ``started`` is when the whole pass began, so every project shares one
    budget. The ids of Ideas that planning or a Build still holds are added to
    ``held``. The result records the slowest retirement, so the live cost
    stays visible.
    """
    result = dict(checks=0, busy=0, left=0, slowest_seconds=0.0)
    stale = [head for head in open_heads(graph)
             if CHECK_TAG in _tags(head['payload']) and now - head['at'] >= CHECK_IDEA_SECONDS]
    started = clock() if started is None else started
    for index, head in enumerate(stale[:CLOSE_LIMIT]):
        if clock() - started >= PASS_SECONDS:
            result['left'] = len(stale) - index
            return result
        before = clock()
        outcome = _retire(graph, head['id'], 'This end-to-end check Idea outlived its check run; '
                          'the check queues a new Idea each run.')
        result['slowest_seconds'] = max(result['slowest_seconds'], round(clock() - before, 3))
        if outcome != 'gone':
            result['checks' if outcome == 'retired' else 'busy'] += 1
        if outcome == 'busy' and held is not None:
            held.add(head['id'])
    result['left'] = max(0, len(stale) - CLOSE_LIMIT)
    return result


def growth(graph, now, held=()):
    """Open automatic Ideas per tag, and the reasons a source looks unclosed.

    An Idea in ``held`` is not counted as overdue: a Build or planning still
    holds it, and the stalled-Build and stranded-planning monitors own that
    (2026-11-26: a check Build in RECOVERY_REQUIRED for a day kept this page
    open)."""
    counts, overdue = {}, {}
    for head in open_heads(graph):
        for tag in _tags(head['payload']):
            if tag in AUTOMATIC_TAGS:
                counts[tag] = counts.get(tag, 0) + 1
                window = AUTOMATIC_TAGS[tag]
                if window is not None and now - head['at'] > window and head['id'] not in held:
                    overdue[tag] = overdue.get(tag, 0) + 1
    problems = [f"{count} open {tag} Ideas (limit {SOURCE_LIMIT})"
                for tag, count in sorted(counts.items()) if count > SOURCE_LIMIT]
    problems += [f"{count} {tag} Ideas open past their closer's window"
                 for tag, count in sorted(overdue.items())]
    return counts, problems


def _state(root):
    try:
        return json.loads((Path(root) / STATE).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}


def _save(root, state):
    path = Path(root) / STATE
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(state, sort_keys=True), encoding='utf-8')
    temporary.replace(path)


def sweep(service, *, now=None, force=False):
    """Run the closers and the growth check, at most once an hour."""
    now = time.time() if now is None else float(now)
    graph = service.graph
    if not hasattr(graph, 'database'):
        return dict(status='unavailable', reason='native_database_required')
    state = _state(service.state_root)
    if not force and 0 <= now - float(state.get('last_run') or 0) < INTERVAL_SECONDS:
        return dict(status='waiting')
    closed, counts, problems = dict(checks=0, busy=0, left=0, slowest_seconds=0.0), {}, []
    started = time.monotonic()
    for project in project_graphs(graph):
        held = set()
        found = close_stale(project, now, started=started, held=held)
        closed = {key: max(closed[key], value) if key == 'slowest_seconds' else closed[key] + value
                  for key, value in found.items()}
        project_counts, project_problems = growth(project, now, held)
        for tag, count in project_counts.items():
            counts[tag] = counts.get(tag, 0) + count
        problems += [f"project {project.project}: {problem}" for problem in project_problems]
    day = time.strftime('%Y-%m-%d', time.gmtime(now))
    paged = state.get('paged_day')
    # A closer working through a backlog (2026-11-26: 42 quiet slowdown
    # Ideas) clears it within a pass or two; only a second pass that still
    # sees a problem means a closer is missing or broken.
    streak = int(state.get('problem_passes') or 0) + 1 if problems else 0
    if problems and streak >= 2 and paged != day:
        from .system_health import page_condition
        page_condition(service, CONDITION, episode=day, source=ACTOR, title='Automatic Ideas are piling up',
                       message='; '.join(problems) + '. A source without a working closer fills the backlog; '
                       'see agentos/backlog_closers.py SOURCES.',
                       no_action_reason='a missing or broken closer needs a code fix')
        paged = day
    elif not problems and paged:
        from .system_health import page_condition
        page_condition(service, CONDITION, cleared=True)
        paged = None
    _save(service.state_root, dict(last_run=now, paged_day=paged, counts=counts, problem_passes=streak))
    return dict(status='swept', **closed, open=counts, problems=problems)
