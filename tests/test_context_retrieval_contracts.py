import unittest
from datetime import datetime, timezone
from age_new.domain import (
    ContextAssembly, ContextAssemblyId, ContextFact, ContextIdentity,
    ContextQueryId, ContextRetrievalRequest, ContextRetrievalResult,
    EvidenceGrade, EvidenceId, EvidenceRef, GraphEdge, GraphEdgeId,
    GraphEdgeType, GraphNode, GraphNodeId, GraphNodeType, WorkspaceId,
)
from age_new.domain.graph import ScopeRef, ScopeType

class ContextRetrievalContractTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)
        self.scope = ScopeRef(ScopeType.WORKSPACE, WorkspaceId("workspace-1"))
        self.node_a = GraphNode(GraphNodeId("node-a"), GraphNodeType.TASK, 1, "task:a", self.scope, self.now, self.now)
        self.node_b = GraphNode(GraphNodeId("node-b"), GraphNodeType.ARTIFACT, 1, "artifact:b", self.scope, self.now, self.now)
        self.evidence = EvidenceRef(EvidenceId("ev-1"), "event:e1", EvidenceGrade("direct"), self.now)
        self.edge = GraphEdge(GraphEdgeId("edge-1"), GraphEdgeType.PRODUCED, self.node_a.node_id, self.node_b.node_id, self.scope, 1, self.now, "event:e1", EvidenceGrade("direct"))

    def request(self, **overrides):
        values = {"query_id": ContextQueryId("query-1"), "scopes": (self.scope,), "root_node_ids": (self.node_a.node_id,)}
        values.update(overrides)
        return ContextRetrievalRequest(**values)

    def test_retrieval_requires_explicit_scope_and_bounded_query(self):
        request = self.request(max_depth=8, max_results=20, time_budget_ms=500)
        self.assertEqual(request.scopes, (self.scope,))
        with self.assertRaises(ValueError):
            self.request(scopes=())
        with self.assertRaises(ValueError):
            self.request(root_node_ids=())
        with self.assertRaises(ValueError):
            self.request(max_depth=33)
        with self.assertRaises(ValueError):
            self.request(max_results=0)
        with self.assertRaises(ValueError):
            self.request(time_budget_ms=0)

    def test_query_requires_typed_unique_roots_and_filters(self):
        with self.assertRaises(TypeError):
            self.request(root_node_ids=(self.node_a.node_id, "bad"))
        with self.assertRaises(ValueError):
            self.request(root_node_ids=(self.node_a.node_id, self.node_a.node_id))
        with self.assertRaises(ValueError):
            self.request(root_node_ids=(), query_text="  ")

    def test_context_fact_validates_path_continuity_and_provenance(self):
        fact = ContextFact(self.node_b, (self.edge,), (self.evidence,))
        self.assertTrue(fact.evidence_backed)
        with self.assertRaises(ValueError):
            ContextFact(self.node_b, (self.edge,), ())
        with self.assertRaises(ValueError):
            ContextFact(self.node_a, (self.edge,), (self.evidence,))

    def test_retrieval_result_rejects_out_of_scope_facts(self):
        request = self.request()
        ContextRetrievalResult(request, (ContextFact(self.node_a),), "snapshot-1", self.now)
        other_scope = ScopeRef(ScopeType.WORKSPACE, WorkspaceId("workspace-2"))
        outside = GraphNode(GraphNodeId("node-x"), GraphNodeType.TASK, 1, "task:x", other_scope, self.now, self.now)
        with self.assertRaises(ValueError):
            ContextRetrievalResult(request, (ContextFact(outside),), "snapshot-1", self.now)

    def test_retrieval_result_requires_reason_when_incomplete(self):
        request = self.request()
        with self.assertRaises(ValueError):
            ContextRetrievalResult(request, (), "snapshot-1", self.now, complete=False)
        result = ContextRetrievalResult(request, (), "snapshot-1", self.now, complete=False, incomplete_reason="time budget exhausted")
        self.assertFalse(result.complete)

    def test_context_assembly_preserves_scope_provenance_and_snapshot(self):
        request = self.request()
        result = ContextRetrievalResult(request, (ContextFact(self.node_a),), "snapshot-9", self.now)
        assembly = ContextAssembly.from_result(result, assembly_id=ContextAssemblyId("assembly-1"))
        self.assertEqual(assembly.query_id, request.query_id)
        self.assertEqual(assembly.snapshot_version, "snapshot-9")
        self.assertEqual(assembly.scopes, request.scopes)

if __name__ == "__main__":
    unittest.main()
