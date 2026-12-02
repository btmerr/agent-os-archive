"""Browser and Agent API share scoped proposal jobs, never human acceptance."""
from urllib.parse import parse_qs
import re

from .library_materials import MaterialError
from .library_review_http import current_document
from .library_agent_review_jobs import ReviewJobs


def routes(method):
    from .server import _AUTH_AGENT, _AUTH_BROWSER
    result=[(method,re.compile(prefix+r'/library/materials/([^/]+)/agent-review'+suffix),review_job_route,auth)
        for prefix,auth in (('/api/v1',_AUTH_BROWSER),('/api/agent/v1',_AUTH_AGENT))
        for suffix in (('', '/cancel') if method=='POST' else ('',))]
    if method=='GET':
        from .library_materials import get_materials
        result.extend([('GET','/api/agent/v1/library/materials',get_materials,_AUTH_AGENT),
            ('GET',re.compile(r'/api/agent/v1/library/materials/([^/]+)'),get_materials,_AUTH_AGENT)])
    from .library_source_http import routes as source_routes
    return result + source_routes(method)


def review_job_route(request,service,parsed,match):
    from .server import _route_deps, _post_ctx
    deps=_route_deps(request)
    def respond(value,status=200):
        if request.command=='POST' and parsed.path.startswith('/api/agent/v1/'):
            ctx=_post_ctx(request)
            ctx.result,ctx.result_status=value,status
        else:
            request._send_json(value,status=status)
    try:
        if not re.fullmatch('[0-9a-f]{32}',match.group(1)):
            raise MaterialError('library.material_id_invalid')
        document=current_document(service,match.group(1))
        jobs=ReviewJobs(service,deps.jobs,deps.canonical_repo_root)
        if request.command=='GET':
            query=parse_qs(parsed.query)
            value=lambda key:(query.get(key) or [''])[0]
            result=jobs.view(document,value('scope') or 'document',value('job_id') or None)
        else:
            body=_post_ctx(request).body
            if parsed.path.endswith('/cancel'):
                if set(body)!={'scope_id','job_id'} or any(not isinstance(v,str) for v in body.values()):
                    raise MaterialError('library.agent_review_fields_invalid')
                result=jobs.cancel(document,body['scope_id'],body['job_id'])
            else:
                result=jobs.start(document,body)
        respond(result)
    except MaterialError as exc:
        respond({'error':exc.code},status=exc.status)
