#!/usr/bin/env python3
"""Bounded query plans and derived-field safety on a disposable PostgreSQL."""

from pathlib import Path
import sys
import time
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agentos.storage.database import Database, Scope, require_project
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.node_reads import select, latest_canaries, latest_policy_changes, _select_query
from agentos.storage.identity import IdentityAdmin
from tools.postgres_core_proof import rejected
from tools.postgres_rehearsal import native_fixture, scoped_identity, proof_cli, stored_before_nul_replacement


def decision_window(graph):
    from agentos.storage import node_reads
    with graph.transaction() as tx:
        old = tx.put_node('Decision', {'options': ['old answer']}, {'creator': 'fixture'})
        for index in range(100):
            tx.put_node('Decision', {'history': 'x' * 20000, 'i': index}, {'creator': 'fixture'})
        for options in (None, [], [1, {}], [''], ['\t'], 'approve', ['approve'], ['\u2003ok']):
            tx.put_node('Decision', {'options': options}, {'creator': 'fixture'})
        tx.put_node('Decision', {'kind': 'ceiling_amendment', 'options': ['approve']}, {'creator': 'fixture'})
        with stored_before_nul_replacement():
            tx.put_node('Decision', {'options': ['approve'], 'text': '\u0000'}, {'creator': 'fixture'})
    def eligible(node):
        options = node.payload.get('options')
        return (node.payload.get('kind') != 'ceiling_amendment' and isinstance(options, list)
                and any(isinstance(value, str) and value.strip() for value in options))
    # The old option-bearing card sits behind 100 newer history rows and is
    # still a candidate; those option-less rows are never decoded.
    expected = [node.id for node in graph.nodes_of_type('Decision', limit=1000) if eligible(node)]
    with patch.object(node_reads, '_node', wraps=node_reads._node) as decoded:
        candidates = node_reads.decision_candidates(graph)
    assert [node.id for node in candidates if eligible(node)] == expected
    assert expected[-1] == old.id and candidates[-1].id == old.id
    assert len(expected) == 4 and decoded.call_count == 5
    answer = graph.put_node('Answer', {'choice': 'approve'}, {'creator': 'fixture'})
    graph.put_edge(answer.id, expected[0], 'answers')
    assert [node.id for node in node_reads.decision_candidates(graph) if eligible(node)] == expected[1:]


def examined(plan):
    own = ((plan.get('Actual Rows', 0) + plan.get('Rows Removed by Filter', 0))
           * plan.get('Actual Loops', 1) if plan.get('Relation Name') == 'graph_nodes' else 0)
    return own + sum(examined(child) for child in plan.get('Plans', []))


def prove(binaries):
    import psycopg
    from psycopg.conninfo import make_conninfo
    from agentos import policy

    with native_fixture(binaries) as (dsn, admin):
        scope, reader, project, private = scoped_identity(admin, 'query proof')
        database = Database(make_conninfo(dsn, user='aos_runtime'))
        graph = ProjectGraph(database, scope, project)
        reading = ProjectGraph(database, Scope(scope.workspace, reader), project)
        hidden = ProjectGraph(database, scope, private)
        key = next(iter(policy.REGISTRY))
        started = time.perf_counter()
        try:
            decision_window(graph)
            with graph.transaction() as tx:
                receipt = tx.put_node('Receipt', {'run': 'wanted', 'effect': 'merge'}, {'creator': 'fixture'})
                for number in range(400):
                    tx.put_node('Event', {'kind': 'noise', 'n': number}, {'creator': 'fixture'})
                    tx.put_node('Receipt', {'run': 'noise', 'effect': 'other'}, {'creator': 'fixture'})
                for number in range(40):
                    canary = tx.put_node('Event', {'kind': 'engine.canary', 'engine': 'codex', 'n': number}, {'creator': 'fixture'})
                    changed = tx.put_node('Event', {'kind': policy.EVENT_KIND, 'key': key, 'n': number}, {'creator': 'fixture'})
                null = tx.put_node('Event', {'kind': 'null', 'n': None, 'nested': {'flag': False}}, {'creator': 'fixture'})
                long = tx.put_node('Event', {'kind': 'x' * 10000}, {'creator': 'fixture'})
            seed_seconds = time.perf_counter() - started
            hidden.put_node('Receipt', {'run': 'wanted', 'effect': 'merge'}, {'creator': 'private'})
            admin.execute('ANALYZE agentos.graph_nodes')
            assert graph.latest_run_receipt('wanted', effect='merge').id == receipt.id
            assert graph.latest_run_receipt('absent', effect='merge') is None
            assert [n.id for n in latest_canaries(graph)] == [canary.id]
            assert [n.id for n in latest_policy_changes(graph)] == [changed.id]
            assert [n.id for n in select(graph, 'Event', payload={'kind': 'x' * 10000}, limit=1)] == [long.id]
            assert [n.id for n in select(graph, 'Event', payload={'kind': 'null', 'n': None, 'nested.flag': False})] == [null.id]
            assert [n.id for n in select(graph, 'Event', payload={'kind': 'null', 'missing': None})] == [null.id]
            assert select(graph, 'Event', payload={'kind': 'null', 'nested.flag': 0}) == []
            plans = {}
            for name, node_type, values in (
                ('absent_event', 'Event', {'kind': 'absent'}),
                ('old_receipt', 'Receipt', {'run': 'wanted', 'effect': 'merge'}),
                ('absent_receipt', 'Receipt', {'run': 'absent', 'effect': 'merge'}),
            ):
                query, params = _select_query(graph, node_type, values, None, (), None, None, 1, True, False, None, True)
                with database.transaction(scope) as conn:
                    require_project(conn, scope, project)
                    plan = conn.execute('EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) ' + query, params).fetchone()['QUERY PLAN'][0]
                inspected = examined(plan['Plan'])
                assert inspected <= 4, (name, inspected, plan)
                plans[name] = {'examined_graph_rows': inspected, 'execution_ms': plan['Execution Time']}
            assert reading.latest_run_receipt('wanted', effect='merge').id == receipt.id
            denied = ProjectGraph(database, reading.scope, private)
            rejected(psycopg.errors.InsufficientPrivilege, lambda: select(denied, 'Receipt', payload={'run': 'wanted'}))
            with database.transaction(scope) as conn:
                require_project(conn, scope, project)
                rejected(psycopg.errors.InsufficientPrivilege,
                    lambda: conn.execute("UPDATE graph_nodes SET query_payload='{}' WHERE id=%s", (receipt.id,)))
            with database.transaction(scope) as conn:
                from agentos.storage.graph import NODE_COLUMNS
                conn.execute(f"INSERT INTO graph_nodes({NODE_COLUMNS},query_payload) "
                    "SELECT workspace_id,project_id,'forged-query',source_order+100000,type,schema_version,"
                    "payload,provenance,digest,chain_hash,envelope_commitment,envelope_chain_hash,created_at,"
                    "'{\"run\":\"forged\"}'::jsonb FROM graph_nodes WHERE workspace_id=%s AND id=%s",
                    (scope.workspace, receipt.id))
                document = conn.execute("SELECT query_payload,query_run FROM graph_nodes WHERE workspace_id=%s "
                    "AND id='forged-query'", (scope.workspace,)).fetchone()
                assert document['query_payload']['run'] == 'wanted'
                assert conn.execute("SELECT %s=md5('wanted') AS correct", (document['query_run'],)).fetchone()['correct']
                raise psycopg.Rollback()
            try:
                with graph.transaction() as tx:
                    rolled = tx.put_node('Receipt', {'run': 'rolled', 'effect': 'merge'}, {'creator': 'fixture'})
                    raise ValueError('fixture rollback')
            except ValueError:
                pass
            assert graph.get(rolled.id) is None and graph.latest_run_receipt('rolled', effect='merge') is None
            assert graph.verify_integrity()['healthy']
            IdentityAdmin(admin).remove_membership(scope.workspace, project, reader)
            rejected(psycopg.errors.InsufficientPrivilege, lambda: latest_canaries(reading))
            # A record stored before put_node replaced U+0000 keeps its bytes.
            # Its query document holds U+FFFD instead (schema version 42), so
            # the receipt is read, never omitted and never taken as an absent
            # effect.
            with stored_before_nul_replacement():
                malformed = graph.put_node('Receipt', {'run': 'bad', 'effect': 'merge', 'raw': '\x00'}, {'creator': 'fixture'})
            assert graph.require(malformed.id).payload['raw'] == '\x00'
            assert graph.latest_run_receipt('bad', effect='merge').id == malformed.id
            assert graph.verify_integrity()['healthy']
            return {'plans': plans, 'seed_seconds': round(seed_seconds, 3),
                    'latest_groups_and_null_semantics': True, 'long_index_keys': True,
                    'original_hashes_and_rollback': True, 'scope_revocation_and_forgery_denied': True,
                    'nul_record_preserved_and_readable': True,
                    'production_connected': False, 'providers_invoked': False}
        finally:
            database.close()


if __name__ == '__main__':
    proof_cli(prove, __doc__)
