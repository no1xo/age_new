"""Operational telemetry for Context Graph generation rebuilds."""
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from age_new.domain.events import DomainEvent
from age_new.persistence import GraphProjectionRebuilder, SQLiteDatabase
from age_new.telemetry import InMemoryTelemetrySink, TelemetryKind


class GraphProjectionTelemetryTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.database = SQLiteDatabase(Path(self.temp_dir.name) / "graph.sqlite3")
        self.database.initialize()

    def tearDown(self):
        self.temp_dir.cleanup()

    def append_event(self):
        event = DomainEvent.now(event_type="task.created", sequence=1, payload={})
        with self.database.transaction() as unit:
            unit.append_event(event)

    def active_generation(self):
        with self.database.transaction() as unit:
            row = unit.connection.execute(
                "SELECT generation_id FROM graph_projection_active WHERE singleton = 1"
            ).fetchone()
            return row["generation_id"]

    def test_success_records_duration_event_count_and_source_watermark(self):
        self.append_event()
        sink = InMemoryTelemetrySink()
        ticks = iter((10.0, 10.125))
        observed_at = datetime(2026, 12, 25, tzinfo=timezone.utc)
        rebuilder = GraphProjectionRebuilder(
            self.database, telemetry=sink,
            duration_clock=lambda: next(ticks), clock=lambda: observed_at,
        )

        result = rebuilder.rebuild(lambda event: (), builder_version=2)

        event, = sink.snapshot()
        self.assertEqual(event.kind, TelemetryKind.GRAPH_REBUILD_SUCCEEDED)
        self.assertEqual(event.duration_ms, 125)
        self.assertEqual(event.projection_name, "context-graph")
        self.assertEqual(event.projection_event_count, result.source_event_count)
        self.assertEqual(event.projection_high_watermark, result.source_high_watermark)
        self.assertEqual(event.projection_event_count, 1)
        self.assertEqual(event.projection_high_watermark, 1)

    def test_failure_records_low_cardinality_error_and_preserves_active_generation(self):
        self.append_event()
        sink = InMemoryTelemetrySink()
        original_generation = self.active_generation()
        ticks = iter((20.0, 20.050))
        rebuilder = GraphProjectionRebuilder(
            self.database, telemetry=sink,
            duration_clock=lambda: next(ticks),
        )

        def broken_builder(event):
            raise RuntimeError("builder failure must not be captured in telemetry")

        with self.assertRaisesRegex(RuntimeError, "builder failure"):
            rebuilder.rebuild(broken_builder, builder_version=2)

        event, = sink.snapshot()
        self.assertEqual(event.kind, TelemetryKind.GRAPH_REBUILD_FAILED)
        self.assertEqual(event.duration_ms, 50)
        self.assertEqual(event.error_code, "RuntimeError")
        self.assertEqual(event.projection_name, "context-graph")
        self.assertIsNone(event.projection_event_count)
        self.assertEqual(self.active_generation(), original_generation)

    def test_broken_telemetry_clock_cannot_change_successful_activation(self):
        sink = InMemoryTelemetrySink()

        def broken_clock():
            raise RuntimeError("telemetry clock unavailable")

        rebuilder = GraphProjectionRebuilder(
            self.database, telemetry=sink, clock=broken_clock,
        )
        result = rebuilder.rebuild(lambda event: (), builder_version=2)

        self.assertEqual(result.state, "active")
        self.assertEqual(sink.snapshot(), ())


if __name__ == "__main__":
    unittest.main()
