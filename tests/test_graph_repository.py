import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from age_new.domain import (
    AgentId, EvidenceGrade, GraphEdgeId, GraphNodeId, TaskId, WorkspaceId,
)
from age_new.domain.graph import (
    GraphEdge, GraphEdgeType, GraphLifecycleState, GraphNode, GraphNodeType,
    ScopeRef, ScopeType,
)
from age_new.persistence import GraphRecordConflict, SQLiteDatabase


class GraphRepositoryTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.database = SQLiteDatabase(Path(self.temp_dir.name) / "graph.sqlite3")
        self.database.initialize()
        self.now = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)
        self.scope = ScopeRef(ScopeType.WORKSPACE, WorkspaceId("workspace-1"))
        self.node_a = self.make_node("node-a", "task:a")
        self.node_b = self.make_node("node-b", "artifact:b", GraphNodeType.ARTIFACT)

    def tearDown(self):
        self.temp_dir.cleanup()

    def make_node(self, node_id, canonical_ref, node_type=GraphNodeType.TASK, scope=None, **kwargs):
        return GraphNode(
            GraphNodeId(node_id), node_type, 1, canonical_ref, scope or self.scope,
            self.now, self.now, **kwargs,
        )

    def make_edge(self, edge_id="edge-1", **kwargs):
        values = {
            "edge_id": GraphEdgeId(edge_id), "edge_type": GraphEdgeType.PRODUCED,
            "from_node": self.node_a.node_id, "to_node": self.node_b.node_id,
            "scope": self.scope, "schema_version": 1, "observed_at": self.now,
            "source_ref": "event:event-1", "evidence_grade": EvidenceGrade("direct"),
        }
        values.update(kwargs)
        return GraphEdge(**values)

    def test_node_and_edge_round_trip_preserves_all_typed_fields(self):
        edge = self.make_edge(valid_from=self.now, valid_until=self.now + timedelta(days=1))
        with self.database.transaction() as uow:
            self.assertTrue(uow.graph.add_node(uow.connection, self.node_a))
            self.assertTrue(uow.graph.add_node(uow.connection, self.node_b))
            self.assertTrue(uow.graph.add_edge(uow.connection, edge))
        with self.database.transaction() as uow:
            self.assertEqual(uow.graph.get_node(uow.connection, self.node_a.node_id), self.node_a)
            self.assertEqual(uow.graph.get_edge(uow.connection, edge.edge_id), edge)

    def test_identical_replay_is_idempotent_but_identifier_reuse_conflicts(self):
        with self.database.transaction() as uow:
            self.assertTrue(uow.graph.add_node(uow.connection, self.node_a))
        with self.database.transaction() as uow:
            self.assertFalse(uow.graph.add_node(uow.connection, self.node_a))
        conflicting = self.make_node("node-a", "task:different")
        with self.assertRaises(GraphRecordConflict):
            with self.database.transaction() as uow:
                uow.graph.add_node(uow.connection, conflicting)

    def test_edge_requires_existing_endpoints_and_matching_scope(self):
        with self.assertRaises(ValueError):
            with self.database.transaction() as uow:
                uow.graph.add_edge(uow.connection, self.make_edge())
        with self.database.transaction() as uow:
            uow.graph.add_node(uow.connection, self.node_a)
            uow.graph.add_node(uow.connection, self.node_b)
        wrong_scope = ScopeRef(ScopeType.TASK, TaskId("task-1"))
        with self.assertRaises(ValueError):
            with self.database.transaction() as uow:
                uow.graph.add_edge(uow.connection, self.make_edge(scope=wrong_scope))

    def test_superseding_edge_requires_existing_same_scope_edge(self):
        previous = self.make_edge("edge-old")
        replacement = self.make_edge("edge-new", supersedes_edge_id=previous.edge_id)
        with self.database.transaction() as uow:
            uow.graph.add_node(uow.connection, self.node_a)
            uow.graph.add_node(uow.connection, self.node_b)
            uow.graph.add_edge(uow.connection, previous)
            uow.graph.add_edge(uow.connection, replacement)
        with self.database.transaction() as uow:
            self.assertEqual(uow.graph.get_edge(uow.connection, replacement.edge_id), replacement)

    def test_scope_queries_are_isolated_and_global_scope_round_trips(self):
        other = self.make_node("node-other", "task:other", scope=ScopeRef(ScopeType.TASK, TaskId("task-1")))
        global_node = self.make_node("node-global", "user:global", scope=ScopeRef(ScopeType.GLOBAL))
        with self.database.transaction() as uow:
            for node in (self.node_a, other, global_node):
                uow.graph.add_node(uow.connection, node)
        with self.database.transaction() as uow:
            self.assertEqual(uow.graph.list_nodes(uow.connection, self.scope), (self.node_a,))
            self.assertEqual(uow.graph.list_nodes(uow.connection, ScopeRef(ScopeType.GLOBAL)), (global_node,))

    def test_edge_adjacency_queries_are_directional_and_deterministic(self):
        edge = self.make_edge()
        with self.database.transaction() as uow:
            uow.graph.add_node(uow.connection, self.node_a)
            uow.graph.add_node(uow.connection, self.node_b)
            uow.graph.add_edge(uow.connection, edge)
        with self.database.transaction() as uow:
            self.assertEqual(uow.graph.list_edges_for_node(uow.connection, self.node_a.node_id, direction="outbound"), (edge,))
            self.assertEqual(uow.graph.list_edges_for_node(uow.connection, self.node_b.node_id, direction="inbound"), (edge,))
            self.assertEqual(uow.graph.list_edges_for_node(uow.connection, self.node_a.node_id, direction="inbound"), ())

    def test_graph_records_are_append_only(self):
        with self.database.transaction() as uow:
            uow.graph.add_node(uow.connection, self.node_a)
            generation_id = uow.graph.active_generation_id(uow.connection)
        with self.assertRaises(sqlite3.IntegrityError):
            with self.database.transaction() as uow:
                uow.connection.execute(
                    "UPDATE graph_generation_nodes SET lifecycle_state = 'tombstoned' "
                    "WHERE generation_id = ? AND node_id = 'node-a'",
                    (generation_id,),
                )
        with self.assertRaises(sqlite3.IntegrityError):
            with self.database.transaction() as uow:
                uow.connection.execute(
                    "DELETE FROM graph_generation_nodes WHERE generation_id = ? AND node_id = 'node-a'",
                    (generation_id,),
                )

    def test_graph_writes_require_transaction(self):
        connection = self.database._connect()
        try:
            with self.assertRaises(RuntimeError):
                self.database_unit_graph(connection)
        finally:
            connection.close()

    def database_unit_graph(self, connection):
        from age_new.persistence.graph_repository import GraphRepository
        GraphRepository().add_node(connection, self.node_a)

    def test_node_listing_excludes_tombstones_only_when_requested(self):
        tombstone = self.make_node("node-tombstone", "task:deleted", lifecycle_state=GraphLifecycleState.TOMBSTONED)
        with self.database.transaction() as uow:
            uow.graph.add_node(uow.connection, tombstone)
        with self.database.transaction() as uow:
            self.assertEqual(uow.graph.list_nodes(uow.connection, self.scope, include_tombstoned=False), ())
            self.assertEqual(uow.graph.list_nodes(uow.connection, self.scope), (tombstone,))


if __name__ == "__main__":
    unittest.main()
