import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from age_new.domain import DomainEvent, EventId, EvidenceGrade, GraphEdgeId, GraphNodeId, TaskId, WorkspaceId
from age_new.domain.graph import GraphEdge, GraphEdgeType, GraphNode, GraphNodeType, ScopeRef, ScopeType
from age_new.persistence import GraphProjectionBatch, GraphProjectionConflict, SQLiteDatabase


class GraphProjectionTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.database = SQLiteDatabase(Path(self.temp_dir.name) / "projection.sqlite3")
        self.database.initialize()
        self.now = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)
        self.scope = ScopeRef(ScopeType.WORKSPACE, WorkspaceId("workspace-1"))
        self.node_a = GraphNode(GraphNodeId("node-a"), GraphNodeType.TASK, 1, "task:a", self.scope, self.now, self.now)
        self.node_b = GraphNode(GraphNodeId("node-b"), GraphNodeType.ARTIFACT, 1, "artifact:b", self.scope, self.now, self.now)
        self.edge = GraphEdge(GraphEdgeId("edge-1"), GraphEdgeType.PRODUCED, self.node_a.node_id, self.node_b.node_id, self.scope, 1, self.now, "event:source-1", EvidenceGrade("direct"))
        self.event = DomainEvent.now(event_type="artifact.created", sequence=1, payload={"artifact_id": "artifact:b"})

    def tearDown(self):
        self.temp_dir.cleanup()

    def batch(self, **overrides):
        values = {"event_id": self.event.event_id, "projection_name": "context-graph", "projection_version": 1, "nodes": (self.node_a, self.node_b), "edges": (self.edge,)}
        values.update(overrides)
        return GraphProjectionBatch(**values)

    def test_projection_requires_source_event(self):
        with self.assertRaises(ValueError):
            with self.database.transaction() as uow:
                uow.apply_graph_projection(self.batch())

    def test_projection_commits_nodes_edges_and_receipt_atomically(self):
        with self.database.transaction() as uow:
            uow.append_event(self.event)
            self.assertTrue(uow.apply_graph_projection(self.batch()))
        with self.database.transaction() as uow:
            self.assertEqual(uow.graph.get_node(uow.connection, self.node_a.node_id), self.node_a)
            self.assertEqual(uow.graph.get_edge(uow.connection, self.edge.edge_id), self.edge)
            receipt = uow.connection.execute("SELECT * FROM graph_projection_receipts").fetchone()
            self.assertEqual(receipt["event_id"], str(self.event.event_id))

    def test_projection_replay_is_idempotent(self):
        batch = self.batch()
        with self.database.transaction() as uow:
            uow.append_event(self.event)
            self.assertTrue(uow.apply_graph_projection(batch))
        with self.database.transaction() as uow:
            self.assertFalse(uow.apply_graph_projection(batch))
            count = uow.connection.execute("SELECT COUNT(*) AS n FROM graph_projection_receipts").fetchone()["n"]
        self.assertEqual(count, 1)

    def test_projection_key_with_changed_content_fails_closed(self):
        batch = self.batch()
        with self.database.transaction() as uow:
            uow.append_event(self.event)
            uow.apply_graph_projection(batch)
        changed = GraphNode(GraphNodeId("node-a"), GraphNodeType.TASK, 1, "task:changed", self.scope, self.now, self.now)
        with self.assertRaises(GraphProjectionConflict):
            with self.database.transaction() as uow:
                uow.apply_graph_projection(self.batch(nodes=(changed, self.node_b)))

    def test_failed_projection_rolls_back_partial_graph_writes_and_receipt(self):
        invalid_edge = GraphEdge(GraphEdgeId("edge-bad"), GraphEdgeType.PRODUCED, self.node_a.node_id, GraphNodeId("missing"), self.scope, 1, self.now, "event:source-1", EvidenceGrade("direct"))
        batch = self.batch(edges=(invalid_edge,))
        with self.assertRaises(ValueError):
            with self.database.transaction() as uow:
                uow.append_event(self.event)
                uow.apply_graph_projection(batch)
        with self.database.transaction() as uow:
            self.assertIsNone(uow.graph.get_node(uow.connection, self.node_a.node_id))
            self.assertIsNone(uow.events.get(uow.connection, self.event.event_id))
            self.assertEqual(uow.connection.execute("SELECT COUNT(*) FROM graph_projection_receipts").fetchone()[0], 0)

    def test_projection_versions_have_independent_receipts(self):
        first = self.batch()
        second_node = GraphNode(GraphNodeId("node-c"), GraphNodeType.OBSERVATION, 1, "observation:c", self.scope, self.now, self.now)
        second = self.batch(projection_version=2, nodes=(second_node,), edges=())
        with self.database.transaction() as uow:
            uow.append_event(self.event)
            self.assertTrue(uow.apply_graph_projection(first))
            self.assertTrue(uow.apply_graph_projection(second))
        with self.database.transaction() as uow:
            count = uow.connection.execute("SELECT COUNT(*) FROM graph_projection_receipts").fetchone()[0]
            self.assertEqual(count, 2)

    def test_projection_writes_require_transaction(self):
        connection = self.database._connect()
        try:
            from age_new.persistence.graph_projector import GraphProjector
            with self.assertRaises(RuntimeError):
                GraphProjector().apply(connection, self.batch())
        finally:
            connection.close()


    def test_projection_receipt_survives_database_reinitialization(self):
        batch = self.batch()
        with self.database.transaction() as uow:
            uow.append_event(self.event)
            self.assertTrue(uow.apply_graph_projection(batch))

        restarted_database = SQLiteDatabase(self.database.path)
        restarted_database.initialize()
        with restarted_database.transaction() as uow:
            self.assertFalse(uow.apply_graph_projection(batch))
            self.assertEqual(
                uow.connection.execute(
                    "SELECT COUNT(*) FROM graph_projection_receipts"
                ).fetchone()[0],
                1,
            )
            self.assertEqual(
                uow.graph.get_node(uow.connection, self.node_a.node_id),
                self.node_a,
            )


if __name__ == "__main__":
    unittest.main()
