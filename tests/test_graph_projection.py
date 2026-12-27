import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from age_new.domain import DomainEvent, EventId, EvidenceGrade, GraphEdgeId, GraphNodeId, TaskId, WorkspaceId
from age_new.domain.graph import GraphEdge, GraphEdgeType, GraphNode, GraphNodeType, ScopeRef, ScopeType
from age_new.persistence import (
    GraphProjectionBatch, GraphProjectionConflict, GraphProjectionRebuilder,
    ProjectionGenerationError, ProjectionGenerationIncomplete, SQLiteDatabase,
)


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

    def test_event_store_projects_event_nodes_and_causal_edges_live_and_on_rebuild(self):
        from age_new.domain.graph import GraphNodeType

        workspace_id = WorkspaceId("causal-workspace")
        task_id = TaskId("causal-task")
        parent = DomainEvent.now(
            event_type="task.created", sequence=1, payload={"state": "Created"},
            workspace_id=workspace_id, task_id=task_id,
        )
        cause = DomainEvent.now(
            event_type="task.lease_expired", sequence=2, payload={"state": "Expired"},
            workspace_id=workspace_id, task_id=task_id,
        )
        child = DomainEvent.now(
            event_type="agent.state_changed", sequence=3, payload={"state": "Dormant"},
            workspace_id=workspace_id, task_id=task_id,
            parent_event_id=parent.event_id, causation_id=cause.event_id,
        )

        with self.database.transaction() as uow:
            for event in (parent, cause, child):
                uow.append_event(event)
            scope = ScopeRef(ScopeType.WORKSPACE, workspace_id)
            nodes = uow.graph.list_nodes(uow.connection, scope)
            event_nodes = {
                node.canonical_ref: node for node in nodes
                if node.node_type is GraphNodeType.EVENT
            }
            self.assertEqual(
                set(event_nodes),
                {f"event:{parent.event_id}", f"event:{cause.event_id}", f"event:{child.event_id}"},
            )
            child_node = event_nodes[f"event:{child.event_id}"]
            edges = uow.graph.list_edges_for_node(
                uow.connection, child_node.node_id, direction="outbound",
            )
            self.assertEqual(
                {edge.edge_type for edge in edges},
                {GraphEdgeType.DERIVED_FROM, GraphEdgeType.CAUSED_BY},
            )
            target_refs = {
                uow.graph.get_node(uow.connection, edge.to_node).canonical_ref
                for edge in edges
            }
            self.assertEqual(
                target_refs,
                {f"event:{parent.event_id}", f"event:{cause.event_id}"},
            )

        restarted_database = SQLiteDatabase(self.database.path)
        restarted_database.initialize()
        self.database = restarted_database
        with self.database.transaction() as uow:
            restored_events = uow.connection.execute(
                "SELECT event_id, sequence FROM events ORDER BY rowid ASC"
            ).fetchall()
            self.assertEqual([row["sequence"] for row in restored_events], [1, 2, 3])
            restored_child = uow.events.get(uow.connection, child.event_id)
            self.assertEqual(restored_child.parent_event_id, parent.event_id)
            self.assertEqual(restored_child.causation_id, cause.event_id)

        rebuilt = GraphProjectionRebuilder(self.database).rebuild(
            lambda event: (), builder_version=2, page_size=1,
        )
        self.assertEqual(rebuilt.source_event_count, 3)
        with self.database.transaction() as uow:
            nodes = uow.graph.list_nodes(
                uow.connection, ScopeRef(ScopeType.WORKSPACE, workspace_id),
            )
            self.assertEqual(
                {node.canonical_ref for node in nodes if node.node_type is GraphNodeType.EVENT},
                {f"event:{parent.event_id}", f"event:{cause.event_id}", f"event:{child.event_id}"},
            )
            child_node = next(
                node for node in nodes if node.canonical_ref == f"event:{child.event_id}"
            )
            edges = uow.graph.list_edges_for_node(
                uow.connection, child_node.node_id, direction="outbound",
            )
            self.assertEqual(
                {edge.edge_type for edge in edges},
                {GraphEdgeType.DERIVED_FROM, GraphEdgeType.CAUSED_BY},
            )
        self.assertTrue(GraphProjectionRebuilder(self.database).is_current(builder_version=2))

    def test_event_appended_at_activation_boundary_is_caught_up_before_switch(self):
        workspace_id = WorkspaceId("activation-race-workspace")
        task_id = TaskId("activation-race-task")
        initial = DomainEvent.now(
            event_type="task.created", sequence=1, payload={"state": "Created"},
            workspace_id=workspace_id, task_id=task_id,
        )
        late_child = DomainEvent.now(
            event_type="task.updated", sequence=2, payload={"state": "Running"},
            workspace_id=workspace_id, task_id=task_id,
            parent_event_id=initial.event_id, causation_id=initial.event_id,
        )
        with self.database.transaction() as uow:
            uow.append_event(initial)
            original_active = uow.graph.active_generation_id(uow.connection)

        class AppendAtActivationBoundary(GraphProjectionRebuilder):
            def _activate(self, generation_id, *, projection_name, builder_version):
                with self.database.transaction() as uow:
                    uow.append_event(late_child)
                return super()._activate(
                    generation_id, projection_name=projection_name,
                    builder_version=builder_version,
                )

        with self.assertRaisesRegex(
            ProjectionGenerationIncomplete, "missing one or more canonical event receipts"
        ):
            AppendAtActivationBoundary(self.database).rebuild(
                lambda event: (), builder_version=2, page_size=1,
            )

        with self.database.transaction() as uow:
            self.assertEqual(
                uow.graph.active_generation_id(uow.connection), original_active,
            )
            self.assertEqual(
                uow.connection.execute("SELECT COUNT(*) FROM events").fetchone()[0], 2,
            )

        rebuilt = GraphProjectionRebuilder(self.database).rebuild(
            lambda event: (), builder_version=2, page_size=1,
        )
        self.assertEqual(rebuilt.source_event_count, 2)
        with self.database.transaction() as uow:
            active = uow.graph.active_generation_id(uow.connection)
            nodes = uow.graph.list_nodes(
                uow.connection, ScopeRef(ScopeType.WORKSPACE, workspace_id),
            )
            self.assertEqual(
                {node.canonical_ref for node in nodes if node.node_type is GraphNodeType.EVENT},
                {f"event:{initial.event_id}", f"event:{late_child.event_id}"},
            )
            child = next(node for node in nodes if node.canonical_ref == f"event:{late_child.event_id}")
            edges = uow.graph.list_edges_for_node(
                uow.connection, child.node_id, direction="outbound",
            )
            self.assertEqual(
                {edge.edge_type for edge in edges},
                {GraphEdgeType.DERIVED_FROM, GraphEdgeType.CAUSED_BY},
            )
        self.assertTrue(GraphProjectionRebuilder(self.database).is_current(builder_version=2))
    def test_event_causal_reference_cannot_cross_graph_scope(self):
        parent = DomainEvent.now(
            event_type="task.created", sequence=1,
            payload={"state": "Created"}, workspace_id=WorkspaceId("workspace-a"),
        )
        child = DomainEvent.now(
            event_type="task.updated", sequence=2,
            payload={"state": "Running"}, workspace_id=WorkspaceId("workspace-b"),
            parent_event_id=parent.event_id,
        )
        with self.database.transaction() as uow:
            uow.append_event(parent)
        with self.assertRaisesRegex(ValueError, "same graph scope"):
            with self.database.transaction() as uow:
                uow.append_event(child)
        with self.database.transaction() as uow:
            self.assertIsNone(uow.events.get(uow.connection, child.event_id))

    def test_event_graph_scope_uses_workspace_task_agent_global_precedence(self):
        from age_new.domain.ids import AgentId
        from age_new.domain.graph import ScopeRef, ScopeType
        from age_new.persistence import EventGraphProjectionBuilder

        builder = EventGraphProjectionBuilder()
        workspace = WorkspaceId("scope-workspace")
        task = TaskId("scope-task")
        agent = AgentId("scope-agent")
        cases = (
            (
                DomainEvent.now(
                    event_type="scope.workspace", sequence=1, payload={},
                    workspace_id=workspace, task_id=task, agent_id=agent,
                ),
                ScopeRef(ScopeType.WORKSPACE, workspace),
            ),
            (
                DomainEvent.now(
                    event_type="scope.task", sequence=1, payload={},
                    task_id=task, agent_id=agent,
                ),
                ScopeRef(ScopeType.TASK, task),
            ),
            (
                DomainEvent.now(
                    event_type="scope.agent", sequence=1, payload={},
                    agent_id=agent,
                ),
                ScopeRef(ScopeType.AGENT_LOCAL, agent),
            ),
            (
                DomainEvent.now(
                    event_type="scope.global", sequence=1, payload={},
                ),
                ScopeRef(ScopeType.GLOBAL),
            ),
        )
        for event, expected_scope in cases:
            with self.subTest(event_type=event.event_type):
                batch = builder.build(event)
                self.assertEqual(batch.nodes[0].scope, expected_scope)

    def test_workspace_scoped_causality_can_cross_task_boundaries(self):
        workspace_id = WorkspaceId("shared-workspace")
        parent_task_id = TaskId("task-parent")
        parent_history = DomainEvent.now(
            event_type="task.started", sequence=1, payload={},
            workspace_id=workspace_id, task_id=parent_task_id,
        )
        parent = DomainEvent.now(
            event_type="task.completed", sequence=2, payload={},
            workspace_id=workspace_id, task_id=parent_task_id,
        )
        child = DomainEvent.now(
            event_type="task.created", sequence=1, payload={},
            workspace_id=workspace_id, task_id=TaskId("task-child"),
            parent_event_id=parent.event_id,
        )
        with self.database.transaction() as uow:
            uow.append_event(parent_history)
            uow.append_event(parent)
            uow.append_event(child)
            scope = ScopeRef(ScopeType.WORKSPACE, workspace_id)
            nodes = uow.graph.list_nodes(uow.connection, scope)
            child_node = next(
                node for node in nodes
                if node.canonical_ref == f"event:{child.event_id}"
            )
            edges = uow.graph.list_edges_for_node(
                uow.connection, child_node.node_id, direction="outbound",
            )
            self.assertEqual(len(edges), 1)
            self.assertEqual(edges[0].edge_type, GraphEdgeType.DERIVED_FROM)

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
        self.assertEqual(count, 2)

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
            self.assertEqual(count, 3)

    def test_rebuild_activates_a_complete_isolated_generation(self):
        second_event = DomainEvent.now(
            event_type="page.observed", sequence=2, payload={"page_id": "page-2"},
        )
        with self.database.transaction() as uow:
            uow.append_event(self.event)
            uow.append_event(second_event)
            uow.apply_graph_projection(self.batch())
        with self.database.transaction() as uow:
            old_generation = uow.graph.active_generation_id(uow.connection)

        rebuilt_node = GraphNode(
            GraphNodeId("node-rebuilt"), GraphNodeType.OBSERVATION, 1,
            "observation:rebuilt", self.scope, self.now, self.now,
        )
        rebuilt_extra_node = GraphNode(
            GraphNodeId("node-rebuilt-extra"), GraphNodeType.OBSERVATION, 1,
            "observation:rebuilt-extra", self.scope, self.now, self.now,
        )

        def builder(event):
            if event.event_id == self.event.event_id:
                return (
                    GraphProjectionBatch(
                        event.event_id, "context-graph", 1,
                        nodes=(rebuilt_node,), edges=(),
                    ),
                    GraphProjectionBatch(
                        event.event_id, "browser-observation-context-graph", 1,
                        nodes=(rebuilt_extra_node,), edges=(),
                    ),
                )
            return ()

        result = GraphProjectionRebuilder(self.database).rebuild(builder, page_size=1)
        self.assertEqual(result.state, "active")
        self.assertEqual(result.source_event_count, 2)
        self.assertEqual(len(result.content_hash), 64)
        with self.database.transaction() as uow:
            self.assertEqual(uow.graph.active_generation_id(uow.connection), result.generation_id)
            self.assertEqual(uow.graph.get_node(uow.connection, rebuilt_node.node_id), rebuilt_node)
            self.assertEqual(uow.graph.get_node(uow.connection, rebuilt_extra_node.node_id), rebuilt_extra_node)
            self.assertIsNone(uow.graph.get_node(uow.connection, self.node_a.node_id))
            old_node = uow.graph.get_node(
                uow.connection, self.node_a.node_id, generation_id=old_generation,
            )
            self.assertEqual(old_node, self.node_a)
            old_state = uow.connection.execute(
                "SELECT state FROM graph_projection_generations WHERE generation_id = ?",
                (old_generation,),
            ).fetchone()["state"]
            self.assertEqual(old_state, "retired")

    def test_is_current_tracks_event_watermark_and_complete_receipts(self):
        rebuilder = GraphProjectionRebuilder(self.database)
        self.assertFalse(rebuilder.is_current())

        empty_generation = rebuilder.rebuild(lambda event: (), page_size=1)
        self.assertEqual(empty_generation.source_event_count, 0)
        self.assertTrue(rebuilder.is_current())

        with self.database.transaction() as uow:
            uow.append_event(self.event)
            uow.apply_graph_projection(self.batch())
        self.assertFalse(rebuilder.is_current())

        rebuilt = rebuilder.rebuild(lambda event: self.batch(), page_size=1)
        self.assertEqual(rebuilt.source_event_count, 1)
        self.assertTrue(rebuilder.is_current())

    def test_live_projection_is_dual_written_while_rebuild_is_in_progress(self):
        second_event = DomainEvent.now(
            event_type="artifact.created", sequence=2,
            payload={"artifact_id": "artifact:second"},
        )
        second_node = GraphNode(
            GraphNodeId("node-second"), GraphNodeType.ARTIFACT, 1,
            "artifact:second", self.scope, self.now, self.now,
        )
        second_batch = GraphProjectionBatch(
            second_event.event_id, "context-graph", 1,
            nodes=(second_node,), edges=(),
        )
        with self.database.transaction() as uow:
            uow.append_event(self.event)
            uow.apply_graph_projection(self.batch())
        rebuilder = GraphProjectionRebuilder(self.database)
        candidate = rebuilder._prepare_generation(
            projection_name="context-graph", builder_version=1,
            generation_id="graph-live-dual-write-test",
        )
        with self.database.transaction() as uow:
            uow.append_event(second_event)
            uow.apply_graph_projection(second_batch)
            receipt_count = uow.connection.execute(
                "SELECT COUNT(*) FROM graph_generation_receipts "
                "WHERE generation_id = ? AND projection_name = 'context-graph' "
                "AND projection_version = 1",
                (candidate,),
            ).fetchone()[0]
        self.assertEqual(receipt_count, 1)

        def builder(event):
            if event.event_id == self.event.event_id:
                return self.batch()
            return second_batch

        result = rebuilder.rebuild(builder, generation_id=candidate)
        with self.database.transaction() as uow:
            self.assertEqual(uow.graph.active_generation_id(uow.connection), result.generation_id)
            self.assertEqual(uow.graph.get_node(uow.connection, self.node_a.node_id), self.node_a)
            self.assertEqual(uow.graph.get_node(uow.connection, second_node.node_id), second_node)

    def test_resumed_stateful_builder_replays_already_completed_events(self):
        second_event = DomainEvent.now(
            event_type="page.observed", sequence=2, payload={"page_id": "page-2"},
        )
        with self.database.transaction() as uow:
            uow.append_event(self.event)
            uow.append_event(second_event)

        def interrupted_builder(event):
            if event.event_id == second_event.event_id:
                raise RuntimeError("simulated replay interruption")
            return self.batch()

        rebuilder = GraphProjectionRebuilder(self.database)
        with self.assertRaises(RuntimeError):
            rebuilder.rebuild(interrupted_builder, page_size=1)

        replayed = []

        def resumed_builder(event):
            replayed.append(event.event_id)
            if event.event_id == self.event.event_id:
                return self.batch()
            return ()

        result = rebuilder.rebuild(resumed_builder, page_size=1)
        self.assertEqual(replayed, [self.event.event_id, second_event.event_id])
        with self.database.transaction() as uow:
            self.assertEqual(uow.graph.active_generation_id(uow.connection), result.generation_id)
            self.assertEqual(uow.graph.get_node(uow.connection, self.node_a.node_id), self.node_a)

    def test_failed_rebuild_does_not_switch_active_generation(self):
        with self.database.transaction() as uow:
            uow.append_event(self.event)
            old_generation = uow.graph.active_generation_id(uow.connection)

        def invalid_builder(event):
            return GraphProjectionBatch(
                EventId("wrong-event"), "context-graph", 1, nodes=(), edges=(),
            )

        with self.assertRaises(ProjectionGenerationError):
            GraphProjectionRebuilder(self.database).rebuild(invalid_builder)
        with self.database.transaction() as uow:
            self.assertEqual(uow.graph.active_generation_id(uow.connection), old_generation)
            candidate = uow.connection.execute(
                "SELECT generation_id, state FROM graph_projection_generations "
                "WHERE state = 'building' AND projection_name = 'context-graph'"
            ).fetchone()
            self.assertIsNotNone(candidate)
            self.assertEqual(candidate["state"], "building")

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
                2,
            )
            self.assertEqual(
                uow.graph.get_node(uow.connection, self.node_a.node_id),
                self.node_a,
            )


if __name__ == "__main__":
    unittest.main()
