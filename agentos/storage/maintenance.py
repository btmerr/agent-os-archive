"""Run existing opt-in live probes on explicitly configured native projects."""

from pathlib import Path
from uuid import UUID

from agentos.attention import Notifier, default_channels
from agentos.live_proof import check_registered
from .bookkeeping import require_coverage
from .database import StorageError, require_project
from .project_graph import ProjectGraph
from .runtime import open_graph


def reconcile_planning_claims(service, owner_alive):
    """Native jobs own expiry; only the legacy store uses PID-based recovery."""
    from agentos.graph import _node
    from agentos.ids import utc_now
    import traceback
    if isinstance(service.graph, ProjectGraph):
        from .jobs import JobStore
        JobStore(service.graph.database, service.graph.blobs).expire(
            service.graph.scope, service.graph.project, limit=100)
        return
    try:
        with service.graph.lock, service.graph.operational() as conn:
            rows = conn.execute(
                "SELECT n.* FROM nodes AS n "
                "WHERE n.type='Idea' "
                "AND json_extract(n.payload, '$.status')='planning' "
                "AND NOT EXISTS (SELECT 1 FROM edges AS e "
                " WHERE e.dst=n.id AND e.type='supersedes' "
                " AND e.kind='asserted') "
                "ORDER BY n.id DESC LIMIT 101"
            ).fetchall()
        with service.graph.lock:
            for row in rows[:100]:
                node = _node(row)
                head, lifecycle_ids = service.idea_queue.resolve_lifecycle(node.id)
                if head.id != node.id:
                    continue
                planning_pid = node.provenance.get("planning_pid")
                if (owner_alive(planning_pid)
                        and not service.idea_queue.current_conversations(
                            lifecycle_ids)
                        or service.idea_queue.active_planning_job_for(
                            lifecycle_ids) is not None
                        or service.idea_queue.has_live_mission_claim(lifecycle_ids)):
                    continue
                requeued = service.graph.put_node(
                    "Idea", {**dict(head.payload), "status": "queued"},
                    {"creator": (
                        "agentos "
                        "(re-queued: planning claim orphaned)")},
                )
                service.graph.put_edge(requeued.id, head.id, "supersedes")
    except Exception as exc:
        try:
            service.graph.put_node("Event", {
                "kind": "planning_claim_sweep.degraded",
                "at": utc_now(),
                "reason": getattr(exc, "code", type(exc).__name__),
            }, {"creator": "agentos"})
        except Exception:
            traceback.print_exc()


def iter_missions_newest_first(graph, *, page_size=None):
    """Yield every Mission node newest first, one page at a time.

    A caller that stops early reads only the pages it needed; the whole
    walk stays inside one read snapshot.
    """
    from .node_reads import iter_select
    with graph.database.read_snapshot(graph.scope):
        yield from iter_select(graph, 'Mission', page_size=page_size)


#: States a Mission never leaves. A sweep between full passes skips them
#: unless their row changed: their tidy-up has already run.
SETTLED_STATES = ("MERGED", "CANCELLED", "ALREADY_SATISFIED")


def supersession_missions(graph, *, since=None):
    """Collect one scoped snapshot in pages before reconciliation writes begin.

    With ``since`` (a UTC datetime), settled Missions whose row has not
    changed since then are left out. On 2026-11-09 every Driver tick walked
    all 1,980 Missions with several reads each, and a tick took 5 to 12
    minutes; 1,943 of them were merged or cancelled long before.
    """
    if since is None:
        return list(iter_missions_newest_first(graph))
    from .project_graph import nodes_by_id
    with graph.database.read_snapshot(graph.scope) as conn:
        require_project(conn, graph.scope, graph.project)
        ids = [row["id"] for row in conn.execute(
            "SELECT id FROM missions WHERE workspace_id=%s AND project_id=%s "
            "AND (state<>ALL(%s) OR updated_at>=%s) ORDER BY id DESC",
            (graph.scope.workspace, graph.project, list(SETTLED_STATES), since))]
    known = nodes_by_id(graph, ids)
    return [known[identity] for identity in ids if identity in known]


def check_live_probes(root, repository_root):
    graph = open_graph(root)
    try:
        raw = graph.runtime_config.get('worker_projects', [str(graph.project)])
        projects = [UUID(value) for value in raw] if isinstance(raw, list) else []
        if not 1 <= len(projects) <= 64 or len(set(projects)) != len(projects) or graph.project not in projects:
            raise StorageError('storage.worker_projects_invalid')
        with graph.database.transaction(graph.scope) as conn:
            require_coverage(conn)
            for project in projects:
                require_project(conn, graph.scope, project, write=True)
        results = []
        for project in projects:
            bound = ProjectGraph(graph.database, graph.scope, project)
            notifier = Notifier(bound, channels=default_channels(bound, Path(root) / 'operational.db'))
            try:
                results.append(check_registered(bound, repository_root=repository_root, notifier=notifier))
            finally:
                notifier.close()
        return {'checked': sum(item['checked'] for item in results), 'projects': results}
    finally:
        graph.close()


def protected_runs(root, settled):
    """Fresh complete-workspace read; unavailable coverage never permits cleanup."""
    from .database import Database, Scope
    from .runtime import private_text, read_config, selected_config
    config = read_config(selected_config(root))
    database = Database(private_text(config['dsn_file']).strip(), max_connections=1)
    scope = Scope(config['workspace'], config['principal'])
    try:
        with database.transaction(scope, snapshot=True) as conn:
            require_project(conn, scope, config['project'])
            require_coverage(conn)
            rows = conn.execute("""WITH active AS MATERIALIZED (
                SELECT id,run_id FROM missions WHERE workspace_id=%s AND NOT state=ANY(%s)
            ) SELECT run_id FROM active WHERE run_id IS NOT NULL
            UNION SELECT convert_from(n.payload,'UTF8')::jsonb #>> '{allocation,run_id}'
            FROM active m JOIN graph_edges e ON e.workspace_id=%s AND e.src=m.id AND e.type='executed_as'
            JOIN graph_nodes n ON n.workspace_id=e.workspace_id AND n.id=e.dst""",
                (scope.workspace, list(settled), scope.workspace))
            return {row['run_id'] for row in rows if row['run_id']}
    finally:
        database.close()


# A planning snapshot folder is named for its planning job. The job's
# conversation association walks back to the conversation root and forward
# to every revision; the root's binding names the Mission.
PLANNING_SNAPSHOT_FACTS = """WITH RECURSIVE folder AS MATERIALIZED (
    SELECT chosen.name, j.status AS own_status,
      CASE WHEN j.association_type='conversation' THEN j.association_id END AS revision
    FROM unnest(%(names)s::text[]) AS chosen(name)
    LEFT JOIN job_current j ON j.workspace_id=%(w)s AND j.id=chosen.name
), back(name,id) AS (
    SELECT name, revision FROM folder WHERE revision IS NOT NULL
    UNION SELECT b.name, e.dst FROM back b CROSS JOIN LATERAL (SELECT e.dst FROM graph_edges e
      WHERE e.workspace_id=%(w)s AND e.src=b.id AND e.kind='asserted' AND e.type='supersedes' OFFSET 0) e
    JOIN graph_nodes n ON n.workspace_id=%(w)s AND n.id=e.dst AND n.type='Conversation'
), roots AS MATERIALIZED (
    SELECT b.name, min(b.id) AS root, count(*) AS found FROM back b
    JOIN graph_nodes n ON n.workspace_id=%(w)s AND n.id=b.id AND n.type='Conversation'
    WHERE NOT EXISTS (SELECT 1 FROM graph_edges e WHERE e.workspace_id=%(w)s AND e.src=b.id
      AND e.kind='asserted' AND e.type='supersedes')
    GROUP BY b.name
), family(name,id) AS (
    SELECT name, root FROM roots WHERE found=1
    UNION SELECT f.name, e.src FROM family f JOIN graph_edges e ON e.workspace_id=%(w)s AND e.dst=f.id
      AND e.kind='asserted' AND e.type='supersedes'
    JOIN graph_nodes n ON n.workspace_id=e.workspace_id AND n.id=e.src AND n.type='Conversation'
) SELECT f.name, f.own_status, r.root, b.mission_id, m.state AS mission_state,
  EXISTS(SELECT 1 FROM family c JOIN job_current j ON j.workspace_id=%(w)s
    AND j.association_type='conversation' AND j.association_id=c.id AND j.status IN ('queued','running')
    WHERE c.name=f.name) AS conversation_job,
  EXISTS(SELECT 1 FROM graph_edges d JOIN graph_nodes n ON n.workspace_id=d.workspace_id
    AND n.id=d.src AND n.type='Decision'
    WHERE d.workspace_id=%(w)s AND d.dst=b.mission_id AND d.kind='asserted' AND d.type='decides'
    AND NOT EXISTS (SELECT 1 FROM graph_edges a WHERE a.workspace_id=d.workspace_id AND a.dst=d.src
      AND a.kind='asserted' AND a.type='answers')) AS open_decision,
  EXISTS(SELECT 1 FROM family c JOIN graph_nodes n ON n.workspace_id=%(w)s AND n.id=c.id
    CROSS JOIN LATERAL (SELECT convert_from(n.payload,'UTF8')::jsonb AS body) p
    WHERE c.name=f.name
    AND NOT EXISTS (SELECT 1 FROM graph_edges s JOIN graph_nodes newer ON newer.workspace_id=s.workspace_id
      AND newer.id=s.src AND newer.type='Conversation'
      WHERE s.workspace_id=n.workspace_id AND s.dst=n.id AND s.type='supersedes')
    AND p.body->>'status' IS DISTINCT FROM 'failed'
    AND coalesce(p.body #>> '{planning_interview,question_batch}','')<>''
    AND coalesce(p.body #>> '{planning_interview,owner_answer}','')='') AS open_question
FROM folder f LEFT JOIN roots r ON r.name=f.name AND r.found=1
LEFT JOIN conversation_bindings b ON b.workspace_id=%(w)s AND b.conversation_root=r.root
LEFT JOIN missions m ON m.workspace_id=%(w)s AND m.id=b.mission_id"""


def planning_snapshot_facts(root, names):
    """Facts for each planning snapshot folder name, from one fresh
    complete-workspace snapshot: its bound conversation root (None when the
    folder's job has no single resolvable conversation), that conversation's
    Mission state, whether a job on the conversation or the folder's own job
    is queued or running, and whether an unanswered Decision on the Mission
    or an unanswered interview question batch is open. None when the store
    is not native, coverage is incomplete or the read is unavailable."""
    from .database import Database, Scope
    from .runtime import private_text, read_config, selected_config
    try:
        selected = selected_config(root)
        if selected is None:
            return None
        config = read_config(selected)
        database = Database(private_text(config['dsn_file']).strip(), max_connections=1)
    except Exception:
        return None
    scope = Scope(config['workspace'], config['principal'])
    try:
        with database.transaction(scope, snapshot=True) as conn:
            require_project(conn, scope, config['project'])
            require_coverage(conn)
            rows = conn.execute(PLANNING_SNAPSHOT_FACTS,
                                {'names': sorted(set(names)), 'w': scope.workspace}).fetchall()
    except Exception:
        return None
    finally:
        database.close()
    return {row['name']: {
        'conversation_root': row['root'], 'mission_id': row['mission_id'],
        'mission_state': row['mission_state'],
        'active_job': row['own_status'] in ('queued', 'running') or bool(row['conversation_job']),
        'open_decision': bool(row['open_decision'] or row['open_question']),
    } for row in rows}
