"""Opaque native job-history pagination scoped to the authenticated binding."""

import base64
import binascii
import json
from urllib.parse import parse_qs

from .service_jobs import ServiceJobs


class JobCursorError(ValueError):
    code = 'planning.cursor_invalid'


def detail(jobs, identity, query):
    if not isinstance(jobs, ServiceJobs):
        return jobs.get(identity)
    graph = jobs.graph
    binding = [str(graph.scope.workspace), str(graph.scope.principal), str(graph.project), identity]
    supplied = parse_qs(query, keep_blank_values=True).get('cursor')
    after = [0, 0]
    if supplied is not None:
        try:
            if len(supplied) != 1 or not 1 <= len(supplied[0]) <= 1024:
                raise ValueError
            payload = json.loads(base64.b64decode(supplied[0], altchars=b'-_', validate=True))
            after = payload['after']
            if (type(payload.get('version')) is not int or payload['version'] != 1 or payload.get('binding') != binding or not isinstance(after, list)
                    or len(after) != 2 or any(type(value) is not int or not 0 <= value < 2**63 for value in after)):
                raise ValueError
        except (ValueError, TypeError, KeyError, AttributeError, binascii.Error, UnicodeDecodeError):
            raise JobCursorError('planning.cursor_invalid') from None
    view = jobs.get(identity, after_attempt=after[0], after_recovery=after[1])
    if view is not None:
        continuation = view.pop('_continuation', None)
        view['next_cursor'] = base64.urlsafe_b64encode(json.dumps(
            {'version': 1, 'binding': binding, 'after': continuation}, separators=(',', ':')).encode()).decode() if continuation else None
    return view
