"""Transfer a complete trusted query in pages inside its caller's transaction.

Use this for complete relations needed before a decision. It does not return a
partial success or resume a command on another tick. Maintenance with partial
progress must instead use an explicit sweep checkpoint.
"""

import re
from uuid import uuid4

PAGE_SIZE = 1000
SQL_PARTS = re.compile(r'''--[^\r\n]*(?:\r\n|\r|\n|$)|/\*|[eE]?'|\$(?:[^\W\d]\w*)?\$|"''')
COMMENT_MARKERS = re.compile(r'/\*|\*/')
UNOBSERVED = 'unknown (no statement from another cursor was observed during this read)'


def quoted_end(query, start, quote, escapes=False):
    """Skip doubled quotes and, for E strings, backslash-escaped characters."""
    while start < len(query):
        char = query[start]
        start += 1
        if escapes and char == '\\':
            start += 1
        elif char == quote:
            if query[start:start + 1] != quote:
                return start, True
            start += 1
    return len(query), False


def comment_end(query, start):
    """Consume the whole block, including nested blocks or an unfinished tail."""
    depth = 1
    while marker := COMMENT_MARKERS.search(query, start):
        depth += 1 if marker[0] == '/*' else -1
        start = marker.end()
        if not depth:
            return start
    return len(query)


def statement(query):
    """A secret-free template: no bound values, literals or composed parts."""
    if isinstance(query, bytes):
        query = query.decode('utf-8', 'replace')
    if not isinstance(query, str):
        return f'<{type(query).__name__} statement>'
    parts, start = [], 0
    while token := SQL_PARTS.search(query, start):
        parts.append(query[start:token.start()])
        marker, start = token[0], token.end()
        replacement = "'?'"
        if marker.startswith('--'):
            replacement = ' '
        elif marker == '/*':
            start, replacement = comment_end(query, start), ' '
        elif marker.startswith('$'):
            end = query.find(marker, start)
            start = len(query) if end < 0 else end + len(marker)
        else:
            start, closed = quoted_end(query, start, marker[-1], escapes=marker.lower() == "e'")
            if marker == '"':
                # Quoted identifiers can contain comment and literal delimiters.
                replacement = query[token.start():start] if closed else '"?"'
        parts.append(replacement)
    parts.append(query[start:])
    text = ' '.join(''.join(parts).split())
    return text if len(text) <= 240 else text[:240] + '...'


def observe(connection, cursor, query):
    """Note a statement another cursor issues while a complete read is open."""
    for read in getattr(connection, 'complete_reads', ()):
        if read['cursor'] is not cursor:
            read['interleaved'] = statement(query)


def complete_rows(conn, query, parameters=()):
    # Catalog import also passes a dict-row cursor on a tuple-row connection.
    # Keep that caller's transaction and row shape. One execution transfers
    # the whole result, so statements on other cursors cannot close it.
    connection = getattr(conn, 'connection', conn)
    reads = getattr(connection, 'complete_reads', None)
    if reads is None:
        reads = connection.complete_reads = []
    with connection.cursor(row_factory=conn.row_factory) as cursor:
        read = {'cursor': cursor, 'interleaved': None,
                'name': getattr(cursor, 'name', None) or 'complete_' + uuid4().hex}
        reads.append(read)
        try:
            cursor.execute(query, parameters)
            while page := cursor.fetchmany(PAGE_SIZE):
                yield from page
        except Exception as exc:
            state = getattr(exc, 'sqlstate', None)
            exc.add_note(f"complete_rows cursor {read['name']}" + (f' sqlstate {state}' if state else '')
                         + f": interleaving statement {read['interleaved'] or UNOBSERVED}")
            raise
        finally:
            reads.remove(read)
