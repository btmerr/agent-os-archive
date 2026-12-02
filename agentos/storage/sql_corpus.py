"""Portable replay corpora from explicitly identified, completed test captures.

``aggregate`` requires the caller's expected session identities; it makes no
claim about workload completeness. ``dumps`` and ``loads`` validate the entire
versioned document, including derived groups and counts. Replay stays under
the caller's control: ``restore_bindings`` returns driver parameters and never
opens a connection or executes SQL. Corpus files contain SQL and values and
belong only in caller-owned test artifacts.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
import datetime
import decimal
import hashlib
import json
from pathlib import PurePosixPath
import re
import uuid
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import sql_capture as capture

SCHEMA = 'agentos-sql-corpus'
VERSION = 1
_JSON_TYPES = ('psycopg.types.json.Json', 'psycopg.types.json.Jsonb')


class CorpusError(ValueError):
    """A capture or document is not a supported, complete replay corpus."""


def _require(condition, reason):
    if not condition:
        raise CorpusError(reason)


def _fields(value, names):
    _require(type(value) is dict and set(value) == set(names.split()), 'invalid fields')


def _text(value):
    return type(value) is str and bool(value)


def _identities(values):
    _require(not isinstance(values, (str, bytes, Mapping)), 'expected session identities required')
    try:
        identities = tuple(values)
    except TypeError as exc:
        raise CorpusError('expected session identities required') from exc
    _require(bool(identities) and all(_text(item) for item in identities), 'invalid session identity')
    _require(len(set(identities)) == len(identities), 'duplicate session identity')
    return identities


def _canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=True, allow_nan=False, separators=(',', ':'))


def _temporal(value):
    _require(value.tzinfo is None or type(value.tzinfo) in (datetime.timezone, ZoneInfo),
             'unsupported timezone')
    return {'iso': value.isoformat(), 'fold': value.fold, 'tzname': value.tzname(),
            'zone': value.tzinfo.key if type(value.tzinfo) is ZoneInfo else None}


def _value(value):
    """Tag every nested value; JSON's bool/int and list/tuple coercions lose types."""
    kind = type(value)
    name = capture._type_name(value)
    if kind in (type(None), bool, int, str):
        payload = value
    elif kind is float:
        payload = value.hex()
    elif kind is bytes:
        payload = value.hex()
    elif kind in (decimal.Decimal, uuid.UUID):
        payload = str(value)
    elif kind in (datetime.datetime, datetime.time):
        payload = _temporal(value)
    elif kind is datetime.date:
        payload = value.isoformat()
    elif kind is datetime.timedelta:
        payload = [value.days, value.seconds, value.microseconds]
    elif kind in (list, tuple):
        name, payload = kind.__name__, [_value(item) for item in value]
    elif kind is dict:
        _require(all(type(key) is str for key in value), 'unsupported dictionary key')
        payload = {key: _value(item) for key, item in value.items()}
    else:
        raise CorpusError('unsupported binding value')
    return {'type': name, 'value': payload}


def _read_value(node):
    _fields(node, 'type value')
    name, value = node['type'], node['value']
    _require(type(name) is str, 'invalid value type')
    scalars = {'NoneType': type(None), 'bool': bool, 'int': int, 'str': str}
    if name in scalars:
        _require(type(value) is scalars[name], 'invalid scalar value')
        result = value
    elif name in ('float', 'bytes', 'decimal.Decimal', 'uuid.UUID', 'datetime.date'):
        _require(type(value) is str, 'invalid encoded scalar')
        readers = {'float': float.fromhex, 'bytes': bytes.fromhex, 'decimal.Decimal': decimal.Decimal,
                   'uuid.UUID': uuid.UUID, 'datetime.date': datetime.date.fromisoformat}
        result = readers[name](value)
    elif name in ('datetime.datetime', 'datetime.time'):
        _fields(value, 'iso fold tzname zone')
        _require(type(value['iso']) is str and type(value['fold']) is int
                 and value['fold'] in (0, 1), 'invalid temporal value')
        kind = datetime.datetime if name == 'datetime.datetime' else datetime.time
        result = kind.fromisoformat(value['iso']).replace(fold=value['fold'])
        if value['zone'] is not None:
            _require(_text(value['zone']), 'invalid timezone')
            result = result.replace(tzinfo=ZoneInfo(value['zone']))
        elif result.tzinfo is not None:
            _require(type(value['tzname']) is str, 'invalid timezone name')
            result = result.replace(tzinfo=datetime.timezone(result.utcoffset(), value['tzname']))
    elif name == 'datetime.timedelta':
        _require(type(value) is list and len(value) == 3
                 and all(type(item) is int for item in value), 'invalid interval')
        result = datetime.timedelta(days=value[0], seconds=value[1], microseconds=value[2])
    elif name in ('list', 'tuple'):
        _require(type(value) is list, 'invalid sequence value')
        items = [_read_value(item) for item in value]
        result = items if name == 'list' else tuple(items)
    elif name == 'dict':
        _require(type(value) is dict, 'invalid dictionary value')
        result = {key: _read_value(item) for key, item in value.items()}
    else:
        raise CorpusError('unsupported value type')
    _require(_canonical(_value(result)) == _canonical(node), 'noncanonical typed value')
    return result


def _binding(binding):
    _require(type(binding) is capture.Binding and binding.supported is True, 'unsupported binding')
    return {'type': binding.type, 'value': _value(binding.value), 'supported': True}


def _read_binding(node):
    _fields(node, 'type value supported')
    _require(node['supported'] is True and type(node['type']) is str, 'unsupported binding')
    value = _read_value(node['value'])
    _require(node['type'] in _JSON_TYPES or node['type'] == capture._type_name(value),
             'unsupported or inconsistent binding type')
    return capture.Binding(node['type'], value)


def _binding_set(bindings):
    if bindings is None:
        return None
    if type(bindings) is dict:
        _require(all(type(key) is str for key in bindings), 'invalid parameter name')
        return {key: _binding(binding) for key, binding in bindings.items()}
    _require(type(bindings) is tuple, 'invalid positional bindings')
    return [_binding(binding) for binding in bindings]


def _read_binding_set(node):
    if node is None:
        return None
    if type(node) is dict:
        return {key: _read_binding(binding) for key, binding in node.items()}
    _require(type(node) is list, 'invalid binding set')
    return tuple(_read_binding(binding) for binding in node)


def restore_bindings(bindings):
    """Restore one captured binding set, including psycopg Json/Jsonb adapters.

    Ordinary values are detached copies. Only the two explicitly supported
    adapters are imported, lazily; artifact type names never trigger imports.
    """
    bindings = _read_binding_set(_binding_set(bindings))

    def restore(binding):
        if binding.type in _JSON_TYPES:
            from psycopg.types.json import Json, Jsonb
            return (Json if binding.type == _JSON_TYPES[0] else Jsonb)(binding.value)
        return binding.value

    if bindings is None:
        return None
    if type(bindings) is dict:
        return {key: restore(binding) for key, binding in bindings.items()}
    return tuple(restore(binding) for binding in bindings)


def _record(record):
    _require(type(record) is capture.Execution, 'invalid execution')
    return {**vars(record), 'bindings': [_binding_set(item) for item in record.bindings],
            'sites': [vars(site) for site in record.sites], 'incomplete': list(record.incomplete)}


def _read_record(node, seq):
    _fields(node, 'seq method cursor sql form bindings sites outcome sqlstate error status rowcount incomplete')
    _require(type(node['seq']) is int and node['seq'] == seq, 'invalid execution sequence')
    _require(node['method'] in ('execute', 'executemany') and node['cursor'] in ('client', 'named')
             and node['form'] in ('str', 'bytes', 'composed'), 'unsupported execution')
    _require(type(node['sql']) is str and node['incomplete'] == [], 'incomplete capture')
    _require(type(node['bindings']) is list and (node['method'] == 'executemany'
             or len(node['bindings']) == 1), 'invalid binding count')
    bindings = tuple(_read_binding_set(item) for item in node['bindings'])
    _require(type(node['sites']) is list and bool(node['sites']), 'missing source chain')
    sites = tuple(_read_site(item) for item in node['sites'])
    _require(node['outcome'] in ('ok', 'error'), 'unfinished execution')
    if node['outcome'] == 'ok':
        _require(node['sqlstate'] is None and node['error'] is None, 'inconsistent success')
        _require(node['status'] is None or type(node['status']) is str, 'invalid status')
        _require(node['rowcount'] is None or type(node['rowcount']) is int, 'invalid rowcount')
    else:
        _require(_text(node['error']) and node['status'] is None and node['rowcount'] is None,
                 'inconsistent failure')
        state = node['sqlstate']
        _require(state is None or (type(state) is str and re.fullmatch('[A-Z0-9]{5}', state)),
                 'invalid SQLSTATE')
    return capture.Execution(**{**node, 'bindings': bindings, 'sites': sites, 'incomplete': ()})


def _read_site(node):
    _fields(node, 'path line function')
    path = node['path']
    _require(_text(path) and not path.startswith('/') and '\\' not in path and ':' not in path
             and '..' not in PurePosixPath(path).parts and str(PurePosixPath(path)) == path
             and path != '.', 'invalid source path')
    _require(type(node['line']) is int and node['line'] > 0 and _text(node['function']), 'invalid source site')
    return capture.Site(**node)


@dataclass(frozen=True)
class CorpusSession:
    """A caller-assigned identity and its connection-local execution sequence."""

    identity: str
    records: tuple[capture.Execution, ...]


@dataclass(frozen=True)
class CorpusGroup:
    """One exact SQL/cursor/signature shape with every qualified occurrence.

    Occurrences are (session identity, execution seq, binding set index).
    An empty executemany has a single occurrence with index None.
    """

    key: str
    sql: str = field(repr=False)
    cursor: str
    signature: tuple | None
    occurrences: tuple[tuple[str, int, int | None], ...]
    sites: tuple[tuple[capture.Site, ...], ...]


@dataclass(frozen=True)
class Corpus:
    """Validated captures in caller-supplied session order; no cross-session clock."""

    sessions: tuple[CorpusSession, ...]
    groups: tuple[CorpusGroup, ...]


def _corpus(sessions, expected):
    identities = _identities(session.identity for session in sessions)
    _require(set(identities) == set(expected), 'missing or unexpected sessions')
    groups = {}
    for session in sessions:
        for record in session.records:
            sets = enumerate(record.bindings) if record.bindings else [(None, None)]
            for index, bindings in sets:
                signature = capture.signature(bindings)
                identity = _canonical([record.sql, record.cursor, signature])
                entry = groups.setdefault(identity, {
                    'key': hashlib.sha256(identity.encode()).hexdigest(), 'sql': record.sql,
                    'cursor': record.cursor, 'signature': signature, 'occurrences': [], 'sites': {}})
                entry['occurrences'].append((session.identity, record.seq, index))
                entry['sites'].setdefault(record.sites, None)
    return Corpus(tuple(sessions), tuple(CorpusGroup(**{**entry,
        'occurrences': tuple(entry['occurrences']), 'sites': tuple(entry['sites'])}) for entry in groups.values()))


def aggregate(sessions, *, expected_sessions):
    """Snapshot closed captures supplied as a mapping or iterable of (id, Session).

    Expected identities are mandatory, distinct and nonempty. A missing
    connection, duplicate identity, reused session, unfinished execution or
    unsupported value rejects the entire corpus; nothing is silently dropped.
    """
    expected = _identities(expected_sessions)
    pairs = list(sessions.items() if isinstance(sessions, Mapping) else sessions)
    result, seen = [], set()
    for identity, session in pairs:
        _require(isinstance(session, capture.Session) and session.closed, 'unfinished session')
        _require(id(session) not in seen, 'duplicate capture session')
        seen.add(id(session))
        records = tuple(_read_record(_record(record), seq) for seq, record in enumerate(session.records))
        result.append(CorpusSession(identity, records))
    return _corpus(result, expected)


def _document(corpus):
    sessions = [{'identity': session.identity, 'closed': True, 'record_count': len(session.records),
                 'records': [_record(record) for record in session.records]} for session in corpus.sessions]
    groups = [{**vars(group), 'sites': [[vars(site) for site in chain] for chain in group.sites]}
              for group in corpus.groups]
    return {'schema': SCHEMA, 'version': VERSION, 'sessions': sessions, 'groups': groups,
            'counts': {'sessions': len(sessions), 'executions': sum(len(item.records) for item in corpus.sessions),
                       'groups': len(groups), 'occurrences': sum(len(item.occurrences) for item in corpus.groups)}}


def dumps(corpus):
    """Serialize only a fully validated corpus, deterministically, as portable JSON."""
    payload = _canonical(_document(corpus))
    loads(payload, expected_sessions=[session.identity for session in corpus.sessions])
    return payload


def _unique(pairs):
    result = {}
    for key, value in pairs:
        _require(key not in result, 'duplicate JSON field')
        result[key] = value
    return result


def loads(payload, *, expected_sessions):
    """Strictly load v1 JSON and verify every reference, count and derived group.

    Caller expectations are supplied again rather than trusted from the file.
    Unknown fields, versions, types and noncanonical value encodings fail closed.
    """
    expected = _identities(expected_sessions)
    try:
        document = json.loads(payload, object_pairs_hook=_unique,
                              parse_constant=lambda _: (_ for _ in ()).throw(CorpusError('invalid JSON number')))
        _fields(document, 'schema version sessions groups counts')
        _require(document['schema'] == SCHEMA and type(document['version']) is int
                 and document['version'] == VERSION, 'unsupported corpus version')
        _require(type(document['sessions']) is list, 'invalid sessions')
        sessions = []
        for item in document['sessions']:
            _fields(item, 'identity closed record_count records')
            _require(item['closed'] is True and type(item['records']) is list, 'unfinished session')
            records = tuple(_read_record(record, seq) for seq, record in enumerate(item['records']))
            sessions.append(CorpusSession(item['identity'], records))
        corpus = _corpus(sessions, expected)
        _require(_canonical(document) == _canonical(_document(corpus)), 'inconsistent corpus groups or counts')
        return corpus
    except CorpusError:
        raise
    except (ValueError, TypeError, KeyError, OverflowError, RecursionError,
            decimal.InvalidOperation, ZoneInfoNotFoundError) as exc:
        raise CorpusError('malformed corpus') from exc
