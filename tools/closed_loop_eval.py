#!/usr/bin/env python3
"""Stage 0 frozen, offline evaluation (no service imports or connections).

Usage: closed_loop_eval.py build --snapshot FILE --output NEW_DIR --as-of UTC
       closed_loop_eval.py verify DIRECTORY

Input is an existing checkpointed report-format SQLite file with nodes, edges,
missions and meta(schema_version=2), with node schema version 1. As-of must cover every row timestamp;
this tool cannot reconstruct historical mutable mission state. Output is private
(0700/0600), canonical JSON, schema closed-loop-corpus.v1. Node IDs are domain
separated SHA256 pseudonyms, never source text; source_digest commits to the
entire source row. Only asserted edges are published. Families join intent,
planning and supersession bindings; their smallest pseudonym determines an
80/10/10 train/validation/test split. Missing bindings remain singleton families.

baseline.json describes recorded observations, not actual outcomes. manifest.json
binds the source bytes, evaluator bytes, schema, as-of, coverage, counts and file
hashes. Verify needs no source. Hashes detect accidental corruption, not malicious
replacement of an entire unsigned bundle; retain the manifest hash separately
when authenticity is required. Source coverage is scoped to the supplied file.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import sqlite3
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agentos.graph import EDGE_TYPES, NODE_TYPES, SCHEMA_VERSION
from agentos.transitions import STATES
from agentos.usage import normalize_usage_observation

SCHEMA = 'closed-loop-corpus.v1'
EVALUATOR = 'closed-loop-eval.v1'
DIGEST = re.compile(r'[0-9a-f]{64}')
CATEGORIES = frozenset({'other', 'usage', 'answer', 'transition', 'deployment',
                        'live_observation', 'effect_failure', 'effect_reconciliation'})
EVENTS = {'run.usage': 'usage', 'workflow.transition': 'transition',
          'live.probe': 'live_observation'}
EFFECTS = {'deploy': 'deployment'}
EFFECTS.update(workflow_effect_failure='effect_failure',
               workflow_effect_reconciliation='effect_reconciliation')


def encoded(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'),
                      ensure_ascii=True, allow_nan=False) + '\n'


def digest_file(path):
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


def commitment(value):
    return hashlib.sha256(encoded(value).encode()).hexdigest()


def safe_id(value):
    if not isinstance(value, str) or not value or '\0' in value:
        raise ValueError('invalid source identifier')
    return commitment(['node-id.v1', value])


def timestamp(value):
    if not isinstance(value, str):
        raise ValueError('timestamp required')
    parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if parsed.tzinfo is None:
        raise ValueError('timestamp must have a timezone')
    return parsed.astimezone(timezone.utc).isoformat(timespec='microseconds').replace('+00:00', 'Z')


def no_symlinks(path):
    path = Path(os.path.abspath(path))
    if any(part.is_symlink() for part in (path, *path.parents)):
        raise ValueError('symlink paths are forbidden')
    return path


def finite(value):
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError('non-finite number')
    if isinstance(value, dict):
        for item in value.values():
            finite(item)
    elif isinstance(value, (tuple, list)):
        for item in value:
            finite(item)


def parse_json(value):
    def pairs(items):
        result = {}
        for key, item in items:
            if key in result:
                raise ValueError('duplicate JSON key')
            result[key] = item
        return result
    result = json.loads(value, object_pairs_hook=pairs)
    finite(result)
    return result


def object_json(value):
    result = parse_json(value)
    if not isinstance(result, dict):
        raise ValueError('JSON object required')
    return result


def bound_time(value, as_of):
    result = timestamp(value)
    if result > as_of:
        raise ValueError('as-of predates snapshot; historical state cannot be reconstructed')
    return result


def source_records(conn, as_of):
    """Stream source rows, retaining only safe projections and ID bindings."""
    nodes, family_links = {}, []
    receipt_runs = {}
    for row in conn.execute('SELECT * FROM nodes ORDER BY id'):
        source = dict(row)
        finite(source)
        payload = object_json(row['payload'])
        object_json(row['provenance'])
        if row['type'] not in NODE_TYPES or row['schema_version'] != 1:
            raise ValueError('unsupported node schema/type')
        if not re.fullmatch(r'sha256:[0-9a-f]{64}', row['digest']):
            raise ValueError('invalid source digest')
        node_id = safe_id(row['id'])
        if node_id in nodes:
            raise ValueError('duplicate node identifier')
        category = 'other'
        if row['type'] == 'Event':
            category = EVENTS.get(payload.get('kind'), 'other')
        elif row['type'] == 'Receipt':
            category = EFFECTS.get(payload.get('effect'), 'other')
        elif row['type'] == 'Answer':
            category = 'answer'
        usage = normalize_usage_observation(payload) if category == 'usage' else None
        nodes[node_id] = dict(record='node', id=node_id, node_type=row['type'],
                              source_digest=commitment(source),
                              at=bound_time(row['created_at'], as_of), category=category,
                              lifecycle='unknown', run_ref=None, tokens=usage.tokens if usage else None,
                              cost_usd=usage.cost_usd if usage else None)
        if row['type'] == 'Receipt' and isinstance(payload.get('run'), str) and payload['run']:
            receipt_runs[node_id] = safe_id(payload['run'])
        if row['type'] == 'Mission':
            binding = payload.get('work_binding')
            for target in (payload.get('idea_id'), payload.get('standing_intent_id'),
                           binding.get('work_id') if isinstance(binding, dict) else None):
                if isinstance(target, str) and target:
                    if target.startswith('idea-'):
                        target = target[len('idea-'):]
                    family_links.append((node_id, safe_id(target)))
    for key, run in receipt_runs.items():
        if run in nodes and nodes[run]['node_type'] == 'Run':
            nodes[key]['run_ref'] = run
    seen_missions = set()
    for row in conn.execute('SELECT * FROM missions ORDER BY mission_id'):
        node_id = safe_id(row['mission_id'])
        if node_id not in nodes or nodes[node_id]['node_type'] != 'Mission':
            raise ValueError('mission state has no Mission node')
        if node_id in seen_missions:
            raise ValueError('duplicate mission state')
        seen_missions.add(node_id)
        finite(dict(row))
        if row['updated_at'] is not None:
            bound_time(row['updated_at'], as_of)
        state = row['state']
        if state is not None and state not in STATES:
            raise ValueError('unsupported mission lifecycle')
        nodes[node_id]['lifecycle'] = state or 'unknown'
        nodes[node_id]['source_digest'] = commitment([nodes[node_id]['source_digest'], dict(row)])
    return nodes, family_links


def source_edges(conn, nodes, as_of):
    for row in conn.execute('SELECT * FROM edges ORDER BY id'):
        finite(dict(row))
        if (type(row['id']) is not int or row['id'] <= 0
                or row['type'] not in EDGE_TYPES or row['kind'] not in {'asserted', 'derived'}):
            raise ValueError('invalid edge')
        src, dst = safe_id(row['src']), safe_id(row['dst'])
        if row['kind'] == 'asserted' and (src not in nodes or dst not in nodes):
            raise ValueError('dangling edge')
        at = bound_time(row['created_at'], as_of)
        if row['kind'] == 'asserted':
            yield dict(record='edge', id=row['id'], src=src, dst=dst,
                       relationship=row['type'], at=at, source_digest=commitment(dict(row)))


def assign_families(nodes, edges, links):
    parent = {key: key for key in nodes}

    def root(key):
        while parent[key] != key:
            parent[key] = parent[parent[key]]
            key = parent[key]
        return key

    def join(left, right):
        a, b = root(left), root(right)
        parent[max(a, b)] = min(a, b)

    for left, right in links:
        if right in nodes and nodes[right]['node_type'] == 'Idea':
            join(left, right)
    for edge in edges:
        left, right = edge['src'], edge['dst']
        types = (nodes[left]['node_type'], nodes[right]['node_type'])
        relation = edge['relationship']
        if ((relation == 'supersedes' and types[0] == types[1])
                or (relation == 'proposes' and types == ('Conversation', 'Mission'))
                or (relation == 'derived_from' and types == ('Conversation', 'Idea'))):
            join(left, right)
    for key, node in nodes.items():
        family = root(key)
        bucket = int(family[:8], 16) % 10
        node.update(family_id=family, split='train' if bucket < 8 else
                    'validation' if bucket == 8 else 'test')


def observation(values):
    known = [value for value in values if value is not None]
    return dict(value=sum(known) if known else None, recorded=len(known), missing=len(values)-len(known))


def baseline_report(nodes, edges):
    """Pure report of safe projections. Absence is never an actual zero."""
    missions = {key: node for key, node in nodes.items() if node['node_type'] == 'Mission'}
    runs, produced, answers, decides, receipts = (defaultdict(set) for _ in range(5))
    for edge in edges:
        src, dst, rel = edge['src'], edge['dst'], edge['relationship']
        types = (nodes[src]['node_type'], nodes[dst]['node_type'])
        if rel == 'executed_as' and types == ('Mission', 'Run'):
            runs[src].add(dst)
        if rel == 'produced' and types[0] in {'Mission', 'Run'}:
            produced[src].add(dst)
        if rel == 'decides' and types == ('Decision', 'Mission'):
            decides[dst].add(src)
        if rel == 'answers' and types == ('Answer', 'Decision'):
            answers[dst].add(src)
        if rel == 'receipt_of' and types == ('Receipt', 'Mission'):
            receipts[dst].add(src)
    receipts_by_run = defaultdict(set)
    for key, node in nodes.items():
        if node['run_ref'] is not None:
            receipts_by_run[node['run_ref']].add(key)
    per_mission = []
    for key, node in sorted(missions.items()):
        artifacts = set(produced[key]) | receipts[key]
        for run in runs[key]:
            artifacts.update(produced[run] | receipts_by_run[run])
        categories = Counter(nodes[item]['category'] for item in artifacts)
        touches = {answer for decision in decides[key] for answer in answers[decision]}
        per_mission.append(dict(id=key, lifecycle=node['lifecycle'],
                                run_count=len(runs[key]), additional_bound_runs=max(0, len(runs[key])-1),
                                recorded_answers=len(touches),
                                deployment_evidence=categories['deployment'],
                                live_observations=categories['live_observation'],
                                effect_failure_evidence=categories['effect_failure'],
                                effect_reconciliation_evidence=categories['effect_reconciliation']))
    usage = [node for node in nodes.values() if node['category'] == 'usage']
    bound_runs = set().union(*runs.values()) if runs else set()
    usage_by_run = {run: {item for item in produced[run] if nodes[item]['category'] == 'usage'}
                    for run in bound_runs}
    bound_usage = set().union(*usage_by_run.values()) if usage_by_run else set()
    unknown = {name: dict(value=None, reason=reason) for name, reason in {
        'outcome_success': 'No authoritative maintained-outcome adjudication in this evaluator.',
        'first_attempt_validity': 'Run order does not establish first-attempt validity.',
        'first_attempt_production_success': 'No maintained production-outcome adjudication.',
        'actual_touch_free_rate': 'Recorded Answers omit unrecorded and out-of-band interventions.',
        'complete_cost': 'Recorded usage does not establish complete billing coverage.',
        'delivery_time': 'Snapshot does not establish approval-to-maintained-outcome duration.',
        'model_turns': 'Usage events do not establish complete model-turn accounting.',
        'retries': 'Additional Runs may be verification or repair; attempt identity is incomplete.',
        'rollback': 'Snapshot does not establish rollback coverage or absence.',
        'maintenance': 'No authoritative longitudinal maintenance evidence.',
        'eligibility': 'No eligibility classification; prose is never classified.',
        'risk': 'No risk classification; prose is never classified.',
        'unresolved_effects': 'Failure/reconciliation receipts alone do not establish current native effect state.',
        'repeated_failure': 'No adjudicated root-cause grouping.',
        'audit_completeness': 'Native jobs, provider inventories and operator history are outside this snapshot.',
    }.items()}
    return dict(schema=SCHEMA, evaluator=EVALUATOR, missions=per_mission,
                lifecycle_counts=dict(sorted(Counter(n['lifecycle'] for n in missions.values()).items())),
                run_nodes=sum(n['node_type'] == 'Run' for n in nodes.values()),
                missions_without_bound_run=sum(not runs[key] for key in missions),
                recorded_usage=dict(events=len(usage), bound_runs=len(bound_runs),
                                    bound_runs_with_usage=sum(bool(items) for items in usage_by_run.values()),
                                    events_without_bound_run=len(usage)-len(bound_usage),
                                    tokens=observation([n['tokens'] for n in usage]),
                                    cost_usd=observation([n['cost_usd'] for n in usage]),
                                    caveat='Recorded event totals only; missing events and duplicate observations cannot be ruled out.'),
                unknown_measures=unknown,
                caveats=['Run counts cover asserted executed_as bindings only; additional Runs are not necessarily retries, and zero bound runs is not proof of no execution.',
                         'Recorded Answers are interventions of unspecified actor; no actual human-touch total is inferred.',
                         'Deployment/live counts require asserted bindings to missions/runs; Receipt.run references are resolved only to bound Runs. Counts do not prove success or maintenance.',
                         'Lifecycle is the frozen missions table; graph Missions without state remain unknown.'])


def write_private(path, value):
    with path.open('x', encoding='utf-8') as stream:
        os.chmod(path, 0o600)
        stream.write(encoded(value))


def snapshot_coverage(conn):
    version = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
    if version is None or version[0] != str(SCHEMA_VERSION):
        raise ValueError('unsupported snapshot schema')
    row = conn.execute("SELECT value FROM meta WHERE key='report_source'").fetchone()
    coverage = object_json(row[0]).get('coverage') if row else None
    return coverage if coverage in {'complete_workspace', 'authorized_projects'} else 'unknown'


def reject_wal(path):
    for suffix in ('-wal', '-journal'):
        sidecar = Path(str(path) + suffix)
        if sidecar.is_symlink() or (sidecar.exists() and sidecar.stat().st_size):
            raise ValueError('snapshot must be checkpointed without an active WAL/journal')


def build(snapshot, output, as_of):
    """Build only from an explicitly supplied existing, immutable analytical file."""
    source, target = no_symlinks(snapshot), no_symlinks(output)
    as_of = timestamp(as_of)
    if not source.is_file() or target.exists():
        raise ValueError('existing snapshot and new output directory required')
    reject_wal(source)
    source_hash = digest_file(source)
    with closing(sqlite3.connect(source.as_uri() + '?mode=ro&immutable=1', uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA query_only=ON')
        if conn.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
            raise ValueError('malformed SQLite snapshot')
        coverage = snapshot_coverage(conn)
        nodes, links = source_records(conn, as_of)
        edges = list(source_edges(conn, nodes, as_of))
        counts = {table: conn.execute(f'SELECT count(*) FROM {table}').fetchone()[0]
                  for table in ('nodes', 'edges', 'missions')}
    assign_families(nodes, edges, links)
    reject_wal(source)
    if digest_file(source) != source_hash:
        raise ValueError('source changed during build')
    target.mkdir(mode=0o700)
    try:
        with (target / 'corpus.jsonl').open('x', encoding='utf-8') as stream:
            os.chmod(target / 'corpus.jsonl', 0o600)
            for node in sorted(nodes.values(), key=lambda item: item['id']):
                stream.write(encoded(node))
            for edge in edges:
                stream.write(encoded(edge))
        report = baseline_report(nodes, edges)
        binding = dict(schema=SCHEMA, evaluator=EVALUATOR, evaluator_sha256=digest_file(Path(__file__)),
                       source_sha256=source_hash, source_schema=SCHEMA_VERSION, as_of=as_of,
                       source_coverage=dict(scope=coverage, counts=counts,
                                            omitted_derived_edges=counts['edges']-len(edges)))
        report['binding'] = binding
        write_private(target / 'baseline.json', report)
        manifest = dict(binding=binding, record_counts=dict(nodes=len(nodes), edges=len(edges)),
                        files={name: digest_file(target / name) for name in ('corpus.jsonl', 'baseline.json')})
        write_private(target / 'manifest.json', manifest)
    except BaseException:
        shutil.rmtree(target)
        raise
    return manifest


def require(condition):
    if not condition:
        raise ValueError('invalid corpus schema or manifest binding')


def validate_node(node):
    require(set(node) == {'record', 'id', 'node_type', 'source_digest', 'at', 'category',
                          'lifecycle', 'run_ref', 'tokens', 'cost_usd', 'family_id', 'split'})
    require(node['node_type'] in NODE_TYPES and node['category'] in CATEGORIES)
    require(node['lifecycle'] in STATES | {'unknown'})
    require(node['node_type'] == 'Mission' or node['lifecycle'] == 'unknown')
    for key in ('id', 'source_digest', 'family_id'):
        require(isinstance(node[key], str) and DIGEST.fullmatch(node[key]))
    bucket = int(node['family_id'][:8], 16) % 10
    require(node['split'] == ('train' if bucket < 8 else 'validation' if bucket == 8 else 'test'))
    for key in ('tokens', 'cost_usd'):
        value = node[key]
        require(value is None or (type(value) in {int, float} and value >= 0))
    require(node['tokens'] is None or type(node['tokens']) is int)
    require(node['run_ref'] is None or (node['node_type'] == 'Receipt'
            and isinstance(node['run_ref'], str) and DIGEST.fullmatch(node['run_ref'])))
    allowed = {'Event': {'other', 'usage', 'transition', 'live_observation'},
               'Receipt': {'other', 'deployment', 'effect_failure', 'effect_reconciliation'},
               'Answer': {'answer'}}
    require(node['category'] in allowed.get(node['node_type'], {'other'}))
    require(node['category'] == 'usage' or (node['tokens'] is None and node['cost_usd'] is None))


def verify(directory):
    """Check closed schemas, hashes, counts, safe records and report bindings."""
    directory = no_symlinks(directory)
    require(directory.is_dir() and {p.name for p in directory.iterdir()} ==
            {'manifest.json', 'corpus.jsonl', 'baseline.json'})
    for name in ('manifest.json', 'corpus.jsonl', 'baseline.json'):
        require(no_symlinks(directory / name).is_file())
    manifest = object_json((directory / 'manifest.json').read_text())
    require(set(manifest) == {'binding', 'record_counts', 'files'})
    binding = manifest['binding']
    require(set(binding) == {'schema', 'evaluator', 'evaluator_sha256', 'source_sha256',
                             'source_schema', 'as_of', 'source_coverage'})
    require(binding['schema'] == SCHEMA and binding['evaluator'] == EVALUATOR
            and binding['source_schema'] == SCHEMA_VERSION)
    for key in ('evaluator_sha256', 'source_sha256'):
        require(isinstance(binding[key], str) and DIGEST.fullmatch(binding[key]))
    require(binding['evaluator_sha256'] == digest_file(Path(__file__)))
    require(timestamp(binding['as_of']) == binding['as_of'])
    coverage = binding['source_coverage']
    require(set(coverage) == {'scope', 'counts', 'omitted_derived_edges'})
    require(coverage['scope'] in {'complete_workspace', 'authorized_projects', 'unknown'})
    require(set(coverage['counts']) == {'nodes', 'edges', 'missions'})
    require(all(type(n) is int and n >= 0 for n in
                [*coverage['counts'].values(), coverage['omitted_derived_edges']]))
    require(set(manifest['files']) == {'corpus.jsonl', 'baseline.json'})
    for name, digest in manifest['files'].items():
        require(digest_file(directory / name) == digest)
    nodes, edges = {}, []
    with (directory / 'corpus.jsonl').open(encoding='utf-8') as stream:
        for line in stream:
            record = object_json(line)
            require(timestamp(record['at']) == record['at'] <= binding['as_of'])
            if record['record'] == 'node':
                validate_node(record)
                require(not edges and record['id'] not in nodes)
                require(not nodes or record['id'] > next(reversed(nodes)))
                nodes[record['id']] = record
            else:
                require(set(record) == {'record', 'id', 'src', 'dst', 'relationship', 'at', 'source_digest'})
                require(record['record'] == 'edge' and type(record['id']) is int and record['id'] > 0)
                require(not edges or record['id'] > edges[-1]['id'])
                require(record['src'] in nodes and record['dst'] in nodes and record['relationship'] in EDGE_TYPES)
                require(isinstance(record['source_digest'], str) and DIGEST.fullmatch(record['source_digest']))
                edges.append(record)
    require(all(node['family_id'] in nodes for node in nodes.values()))
    require(all(node['run_ref'] is None or (node['run_ref'] in nodes and
                nodes[node['run_ref']]['node_type'] == 'Run') for node in nodes.values()))
    require(manifest['record_counts'] == dict(nodes=len(nodes), edges=len(edges)))
    require(coverage['counts']['nodes'] == len(nodes))
    require(coverage['counts']['edges'] == len(edges) + coverage['omitted_derived_edges'])
    require(coverage['counts']['missions'] <= sum(n['node_type'] == 'Mission' for n in nodes.values()))
    report = baseline_report(nodes, edges)
    report['binding'] = binding
    require(object_json((directory / 'baseline.json').read_text()) == report)
    return manifest


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    builder = commands.add_parser('build')
    builder.add_argument('--snapshot', required=True, type=Path)
    builder.add_argument('--output', required=True, type=Path)
    builder.add_argument('--as-of', required=True)
    checker = commands.add_parser('verify')
    checker.add_argument('directory', type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == 'build':
            build(args.snapshot, args.output, args.as_of)
        else:
            verify(args.directory)
    except (OSError, ValueError, TypeError, KeyError, OverflowError, sqlite3.Error, RecursionError):
        print('closed-loop evaluation rejected invalid input or output', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
