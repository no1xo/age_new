import os
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from age_new.domain import DomainEvent, TaskId, WorkspaceId
from age_new.persistence import GraphProjectionRebuilder, SQLiteDatabase


@unittest.skipUnless(os.environ.get("AGE_NEW_RUN_STRESS") == "1", "opt-in Context Graph stress run")
class ContextGraphStressTests(unittest.TestCase):
    def test_concurrent_event_append_and_graph_rebuild_preserve_causality(self):
        writers = int(os.environ.get("AGE_NEW_STRESS_WRITERS", "4"))
        events_per_writer = int(os.environ.get("AGE_NEW_STRESS_EVENTS_PER_WRITER", "2500"))
        batch_size = int(os.environ.get("AGE_NEW_STRESS_BATCH_SIZE", "50"))
        busy_timeout_ms = int(os.environ.get("AGE_NEW_STRESS_BUSY_TIMEOUT_MS", "10000"))
        self.assertTrue(1 <= writers <= 16, "writers must be between 1 and 16")
        self.assertTrue(1 <= events_per_writer <= 100000, "events per writer must be between 1 and 100000")
        self.assertTrue(1 <= batch_size <= 1000, "batch size must be between 1 and 1000")
        self.assertGreaterEqual(busy_timeout_ms, 1000, "busy timeout must be at least 1000 ms")

        total_events = writers * events_per_writer
        expected_causal_edges = 2 * (total_events - writers)
        workspace_id = WorkspaceId("context-graph-stress-workspace")

        with tempfile.TemporaryDirectory() as temporary_directory:
            database = SQLiteDatabase(
                Path(temporary_directory) / "context-graph-stress.sqlite3",
                busy_timeout_ms=busy_timeout_ms,
            )
            database.initialize()

            def append_writer(writer_index: int) -> None:
                task_id = TaskId(f"context-graph-stress-task-{writer_index}")
                previous_event_id = None
                for first_sequence in range(1, events_per_writer + 1, batch_size):
                    last_sequence = min(first_sequence + batch_size, events_per_writer + 1)
                    with database.transaction() as unit_of_work:
                        for sequence in range(first_sequence, last_sequence):
                            event = DomainEvent.now(
                                event_type="stress.observation_recorded",
                                sequence=sequence,
                                payload={"writer": writer_index, "sequence": sequence},
                                workspace_id=workspace_id,
                                task_id=task_id,
                                parent_event_id=previous_event_id,
                                causation_id=previous_event_id,
                            )
                            unit_of_work.append_event(event)
                            previous_event_id = event.event_id

            append_started = time.perf_counter()
            with ThreadPoolExecutor(max_workers=writers) as executor:
                tuple(executor.map(append_writer, range(writers)))
            append_elapsed = time.perf_counter() - append_started

            with database.transaction() as unit_of_work:
                generation_id = unit_of_work.graph.active_generation_id(unit_of_work.connection)
                event_count = unit_of_work.connection.execute(
                    "SELECT COUNT(*) FROM events"
                ).fetchone()[0]
                event_node_count = unit_of_work.connection.execute(
                    "SELECT COUNT(*) FROM graph_generation_nodes WHERE generation_id = ? AND node_type = ?",
                    (generation_id, "Event"),
                ).fetchone()[0]
                causal_edge_count = unit_of_work.connection.execute(
                    "SELECT COUNT(*) FROM graph_generation_edges WHERE generation_id = ? AND edge_type IN (?, ?)",
                    (generation_id, "derived_from", "caused_by"),
                ).fetchone()[0]
            self.assertEqual(event_count, total_events)
            self.assertEqual(event_node_count, total_events)
            self.assertEqual(causal_edge_count, expected_causal_edges)

            rebuild_started = time.perf_counter()
            rebuilt = GraphProjectionRebuilder(database).rebuild(
                lambda event: (), builder_version=2, page_size=128,
            )
            rebuild_elapsed = time.perf_counter() - rebuild_started
            self.assertEqual(rebuilt.source_event_count, total_events)

            with database.transaction() as unit_of_work:
                generation_id = unit_of_work.graph.active_generation_id(unit_of_work.connection)
                self.assertEqual(
                    unit_of_work.connection.execute(
                        "SELECT COUNT(*) FROM graph_generation_nodes WHERE generation_id = ? AND node_type = ?",
                        (generation_id, "Event"),
                    ).fetchone()[0],
                    total_events,
                )
                self.assertEqual(
                    unit_of_work.connection.execute(
                        "SELECT COUNT(*) FROM graph_generation_edges WHERE generation_id = ? AND edge_type IN (?, ?)",
                        (generation_id, "derived_from", "caused_by"),
                    ).fetchone()[0],
                    expected_causal_edges,
                )
                self.assertEqual(
                    unit_of_work.connection.execute(
                        "SELECT COUNT(*) FROM graph_generation_event_receipts WHERE generation_id = ?",
                        (generation_id,),
                    ).fetchone()[0],
                    total_events,
                )

            restarted_database = SQLiteDatabase(database.path, busy_timeout_ms=busy_timeout_ms)
            restarted_database.initialize()
            self.assertTrue(GraphProjectionRebuilder(restarted_database).is_current(builder_version=2))

            print(
                "Context Graph stress: "
                f"events={total_events}, writers={writers}, batch_size={batch_size}, "
                f"append_events_per_second={total_events / append_elapsed:.1f}, "
                f"rebuild_events_per_second={total_events / rebuild_elapsed:.1f}"
            )


if __name__ == "__main__":
    unittest.main()
