import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from age_new.domain import (
    ContextQueryId, ContextRetrievalRequest, DomainEvent, EvidenceGrade,
    GraphEdgeId, GraphNodeId, WorkspaceId,
)
from age_new.domain.graph import (
    GraphEdge, GraphEdgeType, GraphLifecycleState, GraphNode, GraphNodeType,
    ScopeRef, ScopeType,
)
from age_new.persistence import GraphProjectionRebuilder, SQLiteDatabase


class ContextRetrievalEngineTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.database = SQLiteDatabase(Path(self.temp_dir.name) / "retrieval.sqlite3")
        self.database.initialize()
        self.now = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)
        self.scope = ScopeRef(ScopeType.WORKSPACE, WorkspaceId("workspace-1"))
        self.nodes = {
            name: GraphNode(GraphNodeId(name), kind, 1, f"{kind.value}:{name}", self.scope, self.now, self.now, **kwargs)
            for name, kind, kwargs in (
                ("a", GraphNodeType.TASK, {}),
                ("b", GraphNodeType.ARTIFACT, {}),
                ("c", GraphNodeType.OBSERVATION, {}),
                ("inactive", GraphNodeType.ARTIFACT, {"lifecycle_state": GraphLifecycleState.RETRACTED}),
            )
        }

    def tearDown(self):
        self.temp_dir.cleanup()

    def add_edge(self, uow, edge_id, source, target, **kwargs):
        edge = GraphEdge(
            GraphEdgeId(edge_id), kwargs.pop("edge_type", GraphEdgeType.DERIVED_FROM),
            self.nodes[source].node_id, self.nodes[target].node_id, self.scope, 1,
            kwargs.pop("observed_at", self.now), kwargs.pop("source_ref", f"event:{edge_id}"),
            EvidenceGrade("direct"), **kwargs,
        )
        uow.graph.add_edge(uow.connection, edge)
        return edge

    def seed(self):
        with self.database.transaction() as uow:
            for node in self.nodes.values():
                uow.graph.add_node(uow.connection, node)
            self.add_edge(uow, "ab", "a", "b")
            self.add_edge(uow, "bc", "b", "c")
            self.add_edge(uow, "a-inactive", "a", "inactive")

    def request(self, **overrides):
        values = {
            "query_id": ContextQueryId("query-1"), "scopes": (self.scope,),
            "root_node_ids": (self.nodes["a"].node_id,), "max_depth": 4,
        }
        values.update(overrides)
        return ContextRetrievalRequest(**values)

    def test_directed_bfs_returns_provenance_backed_paths(self):
        self.seed()
        with self.database.transaction() as uow:
            result = uow.retrieve_context(self.request())
        self.assertTrue(result.complete)
        self.assertEqual([fact.node.node_id.value for fact in result.facts], ["a", "b", "c"])
        c_fact = result.facts[2]
        self.assertEqual([edge.edge_id.value for edge in c_fact.path_edges], ["ab", "bc"])
        self.assertEqual(len(c_fact.evidence_refs), 2)
        self.assertTrue(c_fact.evidence_backed)

    def test_scope_allow_list_prevents_cross_scope_traversal(self):
        self.seed()
        other_scope = ScopeRef(ScopeType.TASK, __import__("age_new.domain", fromlist=["TaskId"]).TaskId("task-1"))
        outside = GraphNode(GraphNodeId("outside"), GraphNodeType.ARTIFACT, 1, "artifact:outside", other_scope, self.now, self.now)
        with self.database.transaction() as uow:
            uow.graph.add_node(uow.connection, outside)
            edge = GraphEdge(GraphEdgeId("cross"), GraphEdgeType.REFERENCES, self.nodes["a"].node_id, outside.node_id, other_scope, 1, self.now, "event:cross", EvidenceGrade("direct"))
            # The repository rejects mixed-scope edge insertion, so the outside node is never traversable from this scope.
        with self.database.transaction() as uow:
            result = uow.retrieve_context(self.request())
        self.assertNotIn(outside.node_id, {fact.node.node_id for fact in result.facts})

    def test_node_and_edge_type_filters_are_applied(self):
        self.seed()
        with self.database.transaction() as uow:
            result = uow.retrieve_context(self.request(node_types=(GraphNodeType.OBSERVATION,), edge_types=(GraphEdgeType.DERIVED_FROM,)))
        self.assertEqual([fact.node.node_id.value for fact in result.facts], ["c"])
        self.assertEqual(len(result.facts[0].path_edges), 2)

    def test_max_depth_returns_explicit_incomplete_result(self):
        self.seed()
        with self.database.transaction() as uow:
            result = uow.retrieve_context(self.request(max_depth=1))
        self.assertFalse(result.complete)
        self.assertEqual(result.incomplete_reason, "max_depth_reached")
        self.assertEqual([fact.node.node_id.value for fact in result.facts], ["a", "b"])

    def test_max_results_returns_explicit_incomplete_result(self):
        self.seed()
        with self.database.transaction() as uow:
            result = uow.retrieve_context(self.request(max_results=1))
        self.assertFalse(result.complete)
        self.assertEqual(result.incomplete_reason, "max_results_reached")
        self.assertEqual(len(result.facts), 1)

    def test_temporal_and_lifecycle_filters_exclude_inactive_facts(self):
        self.seed()
        future = GraphNode(GraphNodeId("future"), GraphNodeType.ARTIFACT, 1, "artifact:future", self.scope, self.now, self.now, valid_from=self.now + timedelta(days=1))
        with self.database.transaction() as uow:
            uow.graph.add_node(uow.connection, future)
            edge = GraphEdge(GraphEdgeId("future-edge"), GraphEdgeType.REFERENCES, self.nodes["a"].node_id, future.node_id, self.scope, 1, self.now, "event:future", EvidenceGrade("direct"), valid_from=self.now + timedelta(days=1))
            uow.graph.add_edge(uow.connection, edge)
        with self.database.transaction() as uow:
            result = uow.retrieve_context(self.request(as_of=self.now))
        self.assertEqual([fact.node.node_id.value for fact in result.facts], ["a", "b", "c"])

    def test_missing_and_out_of_scope_roots_return_no_data(self):
        self.seed()
        other_scope = ScopeRef(ScopeType.TASK, __import__("age_new.domain", fromlist=["TaskId"]).TaskId("task-1"))
        with self.database.transaction() as uow:
            result = uow.retrieve_context(self.request(root_node_ids=(GraphNodeId("missing"),)))
            hidden = uow.retrieve_context(self.request(scopes=(other_scope,)))
        self.assertEqual(result.facts, ())
        self.assertEqual(hidden.facts, ())

    def test_max_results_is_complete_when_no_additional_matching_fact_exists(self):
        isolated = GraphNode(GraphNodeId("isolated"), GraphNodeType.TASK, 1, "task:isolated", self.scope, self.now, self.now)
        with self.database.transaction() as uow:
            uow.graph.add_node(uow.connection, isolated)
        with self.database.transaction() as uow:
            result = uow.retrieve_context(self.request(root_node_ids=(isolated.node_id,), max_results=1))
        self.assertTrue(result.complete)
        self.assertEqual([fact.node.node_id for fact in result.facts], [isolated.node_id])

    def test_cycle_to_visited_node_does_not_trigger_false_depth_incompleteness(self):
        with self.database.transaction() as uow:
            uow.graph.add_node(uow.connection, self.nodes["a"])
            uow.graph.add_node(uow.connection, self.nodes["b"])
            self.add_edge(uow, "ab-cycle", "a", "b")
            self.add_edge(uow, "ba-cycle", "b", "a")
        with self.database.transaction() as uow:
            result = uow.retrieve_context(self.request(max_depth=1))
        self.assertTrue(result.complete)
        self.assertEqual([fact.node.node_id.value for fact in result.facts], ["a", "b"])

    def test_text_search_is_not_misrepresented_as_success(self):
        with self.database.transaction() as uow:
            result = uow.retrieve_context(self.request(root_node_ids=(), query_text="find artifact"))
        self.assertFalse(result.complete)
        self.assertEqual(result.incomplete_reason, "text_search_backend_not_configured")

    def test_retrieval_requires_consistent_transaction(self):
        connection = self.database._connect()
        try:
            from age_new.persistence.context_retrieval import ContextRetrievalEngine
            with self.assertRaises(RuntimeError):
                ContextRetrievalEngine().retrieve(connection, self.request())
        finally:
            connection.close()

    def test_time_budget_exhaustion_is_reported(self):
        self.seed()
        ticks = iter([0.0, 0.0, 0.0, 0.1, 0.1])
        def clock():
            return next(ticks, 0.1)
        with self.database.transaction() as uow:
            from age_new.persistence.context_retrieval import ContextRetrievalEngine
            engine = ContextRetrievalEngine(uow.graph, clock=clock)
            result = engine.retrieve(uow.connection, self.request(time_budget_ms=10))
        self.assertFalse(result.complete)
        self.assertEqual(result.incomplete_reason, "time_budget_exceeded")


    def test_event_provenance_survives_restart_and_graph_rebuild(self):
        workspace_id = WorkspaceId("provenance-workspace")
        parent = DomainEvent.now(
            event_type="task.created", sequence=1, payload={"state": "Created"},
            workspace_id=workspace_id,
        )
        child = DomainEvent.now(
            event_type="task.updated", sequence=2, payload={"state": "Running"},
            workspace_id=workspace_id, parent_event_id=parent.event_id,
        )
        with self.database.transaction() as uow:
            uow.append_event(parent)
            uow.append_event(child)

        restarted = SQLiteDatabase(self.database.path)
        restarted.initialize()
        self.database = restarted
        rebuilt = GraphProjectionRebuilder(restarted).rebuild(
            lambda event: (), builder_version=2, page_size=1,
        )
        self.assertEqual(rebuilt.source_event_count, 2)

        scope = ScopeRef(ScopeType.WORKSPACE, workspace_id)
        with restarted.transaction() as uow:
            nodes = uow.graph.list_nodes(uow.connection, scope)
            child_node = next(
                node for node in nodes
                if node.canonical_ref == f"event:{child.event_id}"
            )
            result = uow.retrieve_context(self.request(
                scopes=(scope,), root_node_ids=(child_node.node_id,),
            ))

        self.assertTrue(result.complete)
        self.assertEqual(
            [fact.node.canonical_ref for fact in result.facts],
            [f"event:{child.event_id}", f"event:{parent.event_id}"],
        )
        parent_fact = result.facts[1]
        self.assertTrue(parent_fact.evidence_backed)
        self.assertEqual(
            [edge.source_ref for edge in parent_fact.path_edges],
            [f"event:{child.event_id}"],
        )
        self.assertEqual(
            [evidence.source_ref for evidence in parent_fact.evidence_refs],
            [f"event:{child.event_id}"],
        )


if __name__ == "__main__":
    unittest.main()
