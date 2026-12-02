"""Owner suite registration and read-only protected-check results."""
import re
from .errors import ServiceError
from .protected_acceptance import SuiteStore,FIELD


def routes(method):
    from .server import _AUTH_AGENT,_AUTH_BROWSER
    result=[]
    for prefix,auth in (('/api/v1',_AUTH_BROWSER),('/api/agent/v1',_AUTH_AGENT)):
        result.append((method,prefix+'/protected-acceptance/suites',route,auth))
        if method=='POST':result.append((method,re.compile(prefix+r'/protected-acceptance/suites/([^/]+)/revoke'),route,auth))
        if method=='GET':result.append((method,re.compile(prefix+r'/missions/([^/]+)/protected-acceptance'),route,auth))
    return result


def route(request,service,parsed,match):
    from .server import _post_ctx,_route_deps
    def respond(value,status=200):
        if request.command=='POST' and parsed.path.startswith('/api/agent/'):
            ctx=_post_ctx(request);ctx.result,ctx.result_status=value,status
        else:request._send_json(value,status=status)
    try:
        store=SuiteStore(service)
        if request.command=='POST':
            permitted=(_post_ctx(request).principal.owner if parsed.path.startswith('/api/agent/')
                else getattr(request,'_native_browser_owner',False))
            if not permitted:return respond({'error':'protected_acceptance.owner_required'},403)
            from .library_source_registry import owner
            from .library_promotion_context import repositories
            actor=owner(service.graph);body=dict(_post_ctx(request).body)
            if parsed.path.endswith('/revoke'):
                if body:return respond({'error':'protected_acceptance.invalid_suite'},400)
                return respond(store.revoke(match.group(1),actor=actor,owner=True))
            checkout=body.pop('checkout',None)
            choices=repositories(service,service.graph,_route_deps(request).canonical_repo_root)
            selected=next((r for r in choices if r['id']==checkout),None)
            if selected is None:return respond({'error':'protected_acceptance.repository_unavailable'},403)
            if 'repository' in body:return respond({'error':'protected_acceptance.invalid_suite'},400)
            body['repository']=selected['root']
            return respond(store.register(body,actor=actor,owner=True))
        if match is None:
            return respond({'suites':store.metadata()})
        mission=service.graph.get(match.group(1))
        if mission is None or mission.type!='Mission':return respond({'error':'mission.not_found'},404)
        from .protected_acceptance_view import project
        detail={**service.mission_status(mission.id),'mission':dict(mission.payload)}
        return respond(project(service,detail) or dict(required=False,binding='not_required'))
    except ServiceError as exc:respond({'error':exc.code},409)
    except (ValueError,TypeError,KeyError) as exc:respond({'error':'protected_acceptance.invalid_suite'},400)
