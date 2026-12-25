import unittest
from datetime import datetime, timedelta, timezone

from age_new.domain import (
    AgentId,
    GraphEdgeId,
    GraphNodeId,
    TaskId,
    WorkspaceId,
)
from age_new.domain.graph import (
    GraphEdge,
    GraphEdgeType,
    EvidenceGrade,
    GraphLifecycleState,
    GraphNode,
    GraphNodeType,
    ScopeRef,
    ScopeType,
)


class ContextGraphContractTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)
        self.scope = ScopeRef(ScopeType.WORKSPACE, WorkspaceId("workspace-1"))

    def make_node(self, **overrides):
        values = {
            "node_id": GraphNodeId.new(),
            "node_type": GraphNodeType.TASK,
            "schema_version": 1,
            "canonical_ref": "task:task-1",
            "scope": self.scope,
            "created_at": self.now,
            "observed_at": self.now,
        }
        values.update(overrides)
        return GraphNode(**values)

    def make_edge(self, **overrides):
        values = {
            "edge_id": GraphEdgeId.new(),
            "edge_type": GraphEdgeType.DERIVED_FROM,
            "from_node": GraphNodeId("node-a"),
            "to_node": GraphNodeId("node-b"),
            "scope": self.scope,
            "schema_version": 1,
            "observed_at": self.now,
            "source_ref": "event:event-1",
            "evidence_grade": EvidenceGrade("direct"),
        }
        values.update(overrides)
        return GraphEdge(**values)

    def test_scope_requires_matching_typed_identity(self):
        self.assertEqual(ScopeRef(ScopeType.AGENT_LOCAL, AgentId("agent-1")).scope_id, AgentId("agent-1"))
        self.assertEqual(ScopeRef(ScopeType.TASK, TaskId("task-1")).scope_type, ScopeType.TASK)
        self.assertEqual(ScopeRef(ScopeType.GLOBAL).scope_id, None)
        with self.assertRaises(TypeError):
            ScopeRef(ScopeType.TASK, WorkspaceId("wrong-scope"))
        with self.assertRaises(ValueError):
            ScopeRef(ScopeType.GLOBAL, WorkspaceId("not-global"))
        with self.assertRaises(TypeError):
            ScopeRef(ScopeType.WORKSPACE)

    def test_graph_node_requires_canonical_identity_and_scope(self):
        node = self.make_node()
        self.assertEqual(node.node_type, GraphNodeType.TASK)
        self.assertEqual(node.scope, self.scope)
        with self.assertRaises(ValueError):
            self.make_node(canonical_ref=" ")
        with self.assertRaises(TypeError):
            self.make_node(node_id=TaskId("wrong-id"))
        with self.assertRaises(ValueError):
            self.make_node(schema_version=0)

    def test_graph_node_normalizes_timestamps_and_checks_validity_interval(self):
        local = timezone(timedelta(hours=3))
        node = self.make_node(
            created_at=self.now.astimezone(local),
            observed_at=self.now.astimezone(local),
            valid_from=self.now,
            valid_until=self.now + timedelta(seconds=1),
        )
        self.assertEqual(node.created_at, self.now)
        self.assertEqual(node.observed_at, self.now)
        with self.assertRaises(ValueError):
            self.make_node(valid_from=self.now, valid_until=self.now - timedelta(seconds=1))
        with self.assertRaises(ValueError):
            self.make_node(observed_at=datetime(2026, 12, 25, 12, 0))

    def test_graph_node_lifecycle_state_is_typed(self):
        node = self.make_node(lifecycle_state=GraphLifecycleState.TOMBSTONED)
        self.assertEqual(node.lifecycle_state, GraphLifecycleState.TOMBSTONED)
        with self.assertRaises(TypeError):
            self.make_node(lifecycle_state="active")

    def test_graph_edge_requires_typed_endpoints_and_provenance(self):
        edge = self.make_edge()
        self.assertEqual(edge.edge_type, GraphEdgeType.DERIVED_FROM)
        self.assertEqual(edge.source_ref, "event:event-1")
        self.assertEqual(edge.evidence_grade, EvidenceGrade("direct"))
        with self.assertRaises(TypeError):
            self.make_edge(from_node=TaskId("wrong-node"))
        with self.assertRaises(ValueError):
            self.make_edge(source_ref="")
        with self.assertRaises(TypeError):
            self.make_edge(evidence_grade="direct")

    def test_graph_edge_temporal_and_supersession_contract(self):
        previous = GraphEdgeId("edge-old")
        edge = self.make_edge(
            valid_from=self.now,
            valid_until=self.now + timedelta(minutes=1),
            supersedes_edge_id=previous,
        )
        self.assertEqual(edge.supersedes_edge_id, previous)
        with self.assertRaises(ValueError):
            self.make_edge(valid_from=self.now, valid_until=self.now - timedelta(seconds=1))
        with self.assertRaises(TypeError):
            self.make_edge(supersedes_edge_id=GraphNodeId("wrong-edge-id"))

    def test_graph_identity_types_are_not_interchangeable(self):
        self.assertNotEqual(GraphNodeId("same"), GraphEdgeId("same"))
        with self.assertRaises(TypeError):
            self.make_edge(edge_id=GraphNodeId("wrong-edge"))


if __name__ == "__main__":
    unittest.main()
