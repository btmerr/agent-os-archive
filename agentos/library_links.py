"""Bounded link-picker metadata; never materialize full Mission payloads."""
from .library_materials import MaterialError


def search(graph, query='', kind='', before=None, *, full_match=False):
    if len(query) > 300 or kind not in ('', 'Idea', 'Work', 'Build'):
        raise MaterialError('library.link_query_invalid')
    if before and (not isinstance(before, str) or len(before) > 80):
        raise MaterialError('library.link_query_invalid')
    types = {'Idea':'Idea', 'Work':'Conversation', 'Build':'Mission'}
    wanted = [types[kind]] if kind else list(types.values())
    fields = ('title', 'goal', 'text', 'question')
    terms = query.split() if full_match else []
    if hasattr(graph, 'database'):
        from .storage.query_documents import read_scope
        with read_scope(graph) as conn:
            # query_payload is a rebuildable parsed projection; fall back for old rows.
            payload = "coalesce(query_payload,convert_from(payload,'UTF8')::jsonb)"
            title = 'coalesce(' + ','.join(f"nullif({payload}->>'{key}','')" for key in fields) + ",id)"
            matching = ''.join(f" AND position(lower(%s) in lower({title} || ' ' || id))>0" for _ in terms)
            rows = conn.execute(f"SELECT id,type,digest,left({title},500) AS title,"
                f"coalesce((SELECT m.state FROM missions m WHERE m.workspace_id=n.workspace_id "
                f"AND m.project_id=n.project_id AND m.id=n.id),{payload}->>'status') AS status,EXISTS(SELECT 1 FROM graph_edges e "
                "WHERE e.workspace_id=n.workspace_id AND e.project_id=n.project_id "
                "AND e.dst=n.id AND e.type='supersedes' AND e.kind='asserted') AS superseded "
                "FROM graph_nodes n WHERE workspace_id=%s AND project_id=%s AND type=ANY(%s) "
                f"AND (%s='' OR id<%s){matching} ORDER BY id DESC LIMIT 101",
                (graph.scope.workspace,graph.project,wanted,before or '',before or '',*terms)).fetchall()
    else:
        title = 'coalesce(' + ','.join(f"nullif(json_extract(payload,'$.{key}'),'')" for key in fields) + ',id)'
        matching = ''.join(f" AND instr(lower({title} || ' ' || id),lower(?))>0" for _ in terms)
        with graph.lock:
            rows = graph.operational().execute(f"SELECT id,type,digest,substr({title},1,500) AS title,"
                "json_extract(payload,'$.status') AS status,EXISTS(SELECT 1 FROM edges e "
                "WHERE e.dst=n.id AND e.type='supersedes' AND e.kind='asserted') AS superseded "
                f"FROM nodes n WHERE type IN ({','.join('?' for _ in wanted)}) "
                f"AND (?='' OR id<?){matching} ORDER BY id DESC LIMIT 101", (*wanted,before or '',before or '',*terms)).fetchall()
    results = []
    for row in rows[:100]:
        title = row['title'].splitlines()[0][:220]
        if not full_match and not all(term in (title+' '+row['id']).casefold() for term in query.casefold().split()):
            continue
        label, route = {'Idea':('Idea','work/idea-'),'Conversation':('Work','work/conversation-'),
                        'Mission':('Build','builds/')}[row['type']]
        status = {'queued':'Queued','planning':'Planning','retired':'Retired','owner_spec':'Proposed'}.get(row['status'],'') if row['type']=='Idea' else ''
        if full_match and row['type']=='Mission':
            status = (row['status'] or '').replace('_',' ').capitalize()
        results.append(dict(id=row['id'],kind=label,title=title,digest=row['digest'],
            status='Superseded record' if row['superseded'] else status,href=f'/work#/{route}{row["id"]}'))
    return dict(items=results,next_cursor=rows[99]['id'] if len(rows)>100 else None,scanned=min(100,len(rows)))
