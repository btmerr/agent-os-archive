"""Durable native Goal/merge acceptance lookup, including imported requests."""

from .query_pages import complete_rows
from .database import StorageError, require_project


def matching(graph, goal_digest, *, commit=None, unsettled=False):
    # Imported jobs retain their original metadata. Read the immutable request
    # itself instead of inferring the Goal from mutable display metadata.
    with graph.database.transaction(graph.scope) as conn:
        require_project(conn, graph.scope, graph.project)
        rows = list(complete_rows(conn, "SELECT j.id AS job_id,j.status,a.error_code,j.request_ref FROM job_current j "
            "JOIN job_attempts a ON a.workspace_id=j.workspace_id AND a.job_id=j.id AND a.attempt=j.current_attempt "
            "WHERE j.workspace_id=%s AND j.project_id=%s AND j.kind='goal_acceptance' "
            "AND (NOT %s OR j.status<>'done') ORDER BY j.accepted_at DESC,j.id DESC",
            (graph.scope.workspace, graph.project, unsettled)))

        if rows and graph.blobs is None:
            raise StorageError('storage.planning_blobs_required')
        matches = []
        for row in rows:
            request = graph.blobs.read_json(row.pop('request_ref'))
            if (isinstance(request, dict) and request.get('goal_digest') == goal_digest
                    and (commit is None or request.get('merge_commit') == commit)):
                matches.append(row)
        return matches


def existing(service, request):
    """Called under the workspace writer lock before accepting a new job."""
    from agentos.goal_acceptance import _authority, _record

    _authority(service, request)
    graph = service.graph
    jobs = matching(graph, request['goal_digest'], commit=request['merge_commit'])
    if jobs:
        return True, jobs[0]['job_id']
    if _record(graph, request['goal_digest'], request['merge_commit'], request['actor']):
        return True, None
    return False, None
