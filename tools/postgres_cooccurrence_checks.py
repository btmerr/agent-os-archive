"""Native derived relationships: isolated fixtures, shared scoring, no execution."""

from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from agentos.cooccurrence import TOP_K, settle_mission, rebuild_cooccurrence
from agentos.graph import GraphError
from agentos.storage.database import Scope, StorageError
from agentos.storage.graph import GraphStore
from agentos.storage.identity import IdentityAdmin
from agentos.storage.project_graph import ProjectGraph
from tools.postgres_core_proof import rejected


def exercise_cooccurrence(admin, database, scope, reader):
    import psycopg

    catalog = IdentityAdmin(admin)
    project = catalog.project(scope.workspace, "derived cache fixture")
    private = catalog.project(scope.workspace, "private derived cache fixture")
    for identity in (project, private):
        catalog.membership(scope.workspace, identity, scope.principal, "owner")
    catalog.membership(scope.workspace, project, reader, "reader")
    graph = ProjectGraph(database, scope, project)
    reading = ProjectGraph(database, Scope(scope.workspace, reader), project)
    hidden = ProjectGraph(database, scope, private)

    def mission(target, label, paths):
        return target.put_node("Mission", {"goal": label, "writable_paths": paths,
            "repository": {"root": "/fixture/common-root"}}, {"creator": "fixture"})

    missions = [mission(graph, f"candidate-{index}", [f"src/widget/item{index}.py"]) for index in range(12)]
    secret = mission(hidden, "private-matching-candidate", ["src/widget/private.py"])
    before = graph.mutation_token()
    rejected(psycopg.errors.InsufficientPrivilege, lambda: settle_mission(reading, missions[0].id))
    rejected(GraphError, lambda: settle_mission(graph, secret.id))
    assert graph.mutation_token() == before
    original = GraphStore.put_edge
    def fail_after_insert(self, *args, **kwargs):
        original(self, *args, **kwargs)
        raise RuntimeError("fixture derived insertion failure")
    with patch.object(GraphStore, "put_edge", fail_after_insert):
        rejected(RuntimeError, lambda: settle_mission(graph, missions[0].id))
    assert graph.mutation_token() == before
    with ThreadPoolExecutor(max_workers=3) as workers:
        results = list(workers.map(lambda node: settle_mission(graph, node.id), missions))
    assert sum(result.edges_added for result in results) > 0
    logical_pairs = set()
    for node in missions:
        pairs = reading.neighbors(node.id, edge_type="derived_from", direction="both", kind="derived")
        assert len(pairs) <= TOP_K
        assert len({other.id for _, other in pairs}) == len(pairs)
        assert all(other.id != secret.id and edge.method == "cooccurrence" and 0 < edge.weight <= 1
                   for edge, other in pairs)
        logical_pairs.update(tuple(sorted((node.id, other.id))) for _, other in pairs)
        assert not graph.neighbors(node.id, edge_type="derived_from", direction="both")
    assert len(logical_pairs) == sum(result.edges_added for result in results)
    # Derived writes do not manufacture immutable facts or alter asserted history.
    assert graph.mutation_token()[:2] == before[:2]
    before = graph.mutation_token()
    assert settle_mission(ProjectGraph(database, scope, project), missions[0].id).edges_added == 0
    assert graph.mutation_token() == before
    roots = [mission(graph, f"root-only-{index}", []) for index in range(2)]
    assert settle_mission(graph, roots[0].id).edges_added == 0
    wrong = graph.put_node("Event", {}, {"creator": "fixture"})
    rejected(StorageError, lambda: settle_mission(graph, wrong.id))
    # A linked Idea contributes tokens using asserted, project-only navigation.
    related = [mission(graph, f"linked-{index}", []) for index in range(2)]
    for node in related:
        idea = graph.put_node("Idea", {"text": "Inspect zeta/independent/focus.rs"}, {"creator": "fixture"})
        conversation = graph.put_node("Conversation", {"turns": []}, {"creator": "fixture"})
        graph.put_edge(conversation.id, node.id, "proposes")
        graph.put_edge(conversation.id, idea.id, "derived_from")
    assert settle_mission(graph, related[0].id).edges_added == 1
    catalog.membership(scope.workspace, project, reader, "writer")
    assert settle_mission(reading, related[0].id).edges_added == 0
    catalog.membership(scope.workspace, project, reader, "reader")
    rejected(psycopg.errors.InsufficientPrivilege, lambda: settle_mission(reading, related[0].id))
    exercise_rebuild(graph, reading, hidden, roots, related)
    return graph


def exercise_rebuild(graph, reading, hidden, roots, related):
    import psycopg
    from agentos.storage.graph import project_neighbors

    def visible(target, node):
        return {(other.id, edge.method, edge.weight) for edge, other in target.neighbors(
            node.id, edge_type='derived_from', direction='both', kind='derived')}

    stale = graph.put_edge(roots[0].id, roots[1].id, 'derived_from', kind='derived', method='cooccurrence', weight=0.5)
    graph.put_edge(roots[0].id, roots[1].id, 'derived_from', kind='derived', method='fixture-other', weight=0.2)
    old = visible(reading, roots[0])
    assert len(old) == 2
    foreign = [hidden.put_node('Mission', {'goal': 'private'}, {'creator': 'fixture'}) for _ in range(2)]
    hidden.put_edge(foreign[0].id, foreign[1].id, 'derived_from', kind='derived', method='cooccurrence', weight=0.4)
    private_before = visible(hidden, foreign[0])
    before = graph.mutation_token()
    rejected(psycopg.errors.InsufficientPrivilege, lambda: rebuild_cooccurrence(reading))
    from agentos.storage import cooccurrence as native
    publish = native._publish
    def interrupted(*args):
        publish(*args)
        raise RuntimeError('replacement interrupted')
    with patch.object(native, '_publish', side_effect=interrupted):
        rejected(RuntimeError, lambda: rebuild_cooccurrence(graph))
    assert graph.mutation_token() == before and visible(reading, roots[0]) == old
    # Existing readers keep the old complete cache; new readers see replacement.
    with reading.database.transaction(reading.scope, snapshot=True) as conn:
        prior = project_neighbors(conn, reading.scope, reading.project, roots[0].id, kind='derived')
        with ThreadPoolExecutor(max_workers=1) as workers:
            assert workers.submit(rebuild_cooccurrence, graph).result(timeout=30) > 0
        assert project_neighbors(conn, reading.scope, reading.project, roots[0].id, kind='derived') == prior
    assert visible(reading, roots[0]) == {(roots[1].id, 'fixture-other', 0.2)}
    first = visible(reading, related[0])
    assert first and rebuild_cooccurrence(graph) > 0 and visible(reading, related[0]) == first
    with graph.database.transaction(graph.scope) as conn:
        assert conn.execute('SELECT 1 FROM graph_edges WHERE workspace_id=%s AND id=%s',
            (graph.scope.workspace, stale.id)).fetchone()
    assert graph.verify_integrity()['healthy']
    assert visible(hidden, foreign[0]) == private_before
    from agentos.storage.derived_cache import reset
    method = 'fixture-\u03bb-\U0001f680'
    for _ in range(2):
        graph.put_edge(roots[0].id, roots[1].id, 'derived_from', kind='derived', method=method, weight=0.3)
        assert (roots[1].id, method, 0.3) in visible(reading, roots[0])
        with graph.transaction() as tx:
            reset(tx, method)
        assert visible(reading, roots[0]) == {(roots[1].id, 'fixture-other', 0.2)}
    graph.put_edge(roots[0].id, roots[1].id, 'derived_from', kind='derived', method=method, weight=0.4)
    assert visible(reading, roots[0]) == {(roots[1].id, 'fixture-other', 0.2), (roots[1].id, method, 0.4)}
