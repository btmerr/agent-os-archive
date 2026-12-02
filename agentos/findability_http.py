"""Authenticated browser and agent routes for the shared search read model."""
import re
from urllib.parse import parse_qs

from .findability import search
from .library_materials import MaterialError
from .library_source_http import catalog_for
from .product_core import ProductError


def routes(method):
    from .server import _AUTH_AGENT, _AUTH_BROWSER
    if method != 'GET':
        return []
    return [(method, re.compile(prefix + '/search'), search_route, auth)
            for prefix, auth in (('/api/v1', _AUTH_BROWSER), ('/api/agent/v1', _AUTH_AGENT))]


def search_route(request, service, parsed, match):
    query = parse_qs(parsed.query, keep_blank_values=True)
    value = lambda key: (query.get(key) or [''])[0]
    try:
        try:
            catalog = catalog_for(service)
        except (MaterialError, OSError):
            # Keep Work and Builds available when Library configuration cannot
            # be read, while reporting that this search has missing coverage.
            from types import SimpleNamespace
            catalog = SimpleNamespace(sources=[], scan=lambda: ([], [dict(id='library', status='unavailable')]))
        result = search(service, catalog, query=value('q'), repository=value('repository'),
            state=value('state'), type=value('type'), offset=value('offset'),
            limit=value('limit'), selected=value('selected'))
        request._send_json(result)
    except MaterialError as exc:
        request._send_json({'error': exc.code}, status=exc.status)
    except ProductError as exc:
        request._send_json({'error': exc.code}, status=400)
