"""Read source attachments without modifying or starting the linked work."""
from copy import copy

from .library_comparison import project_graph, record
from .library_materials import MaterialError
from .storage.node_reads import iter_select


def references(service, catalog, target):
    graph=service.graph
    record(graph,target)
    head=graph.head_of(target).id
    result=[];seen=set()
    for kind in ('library.attachment_origin','library.promotion_origin'):
        for node in iter_select(graph,'Evidence',payload={'kind':kind},insertion_order=True):
            p=node.payload
            try:
                source=copy(service);source.graph=project_graph(graph,p['source_project_id'],owner=False)
                ident=p.get('link_id') or p.get('promotion_id')
                saved=source.graph.get(ident)
                if not saved:continue
                data=saved.payload
                linked=p.get('target_id') or data.get('idea_id')
                if not linked or graph.head_of(linked).id!=head or ident in seen:continue
                from .library_source_http import catalog_for
                origin=catalog if str(source.graph.project)==str(graph.project) else catalog_for(source)
                if data.get('draft_revision'):
                    draft=source.graph.require(data['draft_revision']).payload
                    doc=origin.get(data['material_id'],draft['source_digest'])
                else:continue
                result.append(dict(id=ident,title=doc['title'],note=data.get('note',''),
                    material_id=doc['id'],digest=doc['digest'],source_project_id=p['source_project_id'],
                    href='/work#/library?id='+doc['id']+'&digest='+doc['digest'],
                    same_project=str(source.graph.project)==str(graph.project)))
                seen.add(ident)
            except (MaterialError,KeyError):continue
    from .library_sections import attached
    return result+attached(service,catalog,head)
