import unittest
from datetime import datetime, timezone

from age_new.telemetry import (
    InMemoryTelemetrySink, TelemetryEvent, TelemetryKind, record_telemetry,
)


class InMemoryTelemetrySinkTests(unittest.TestCase):
    def event(self, ref):
        return TelemetryEvent(
            TelemetryKind.INFERENCE_SUCCEEDED,
            datetime(2026, 12, 25, tzinfo=timezone.utc),
            request_ref=ref,
        )

    def test_sink_is_bounded_and_returns_immutable_snapshot(self):
        sink = InMemoryTelemetrySink(max_events=2)
        sink.record(self.event("one"))
        sink.record(self.event("two"))
        sink.record(self.event("three"))
        events = sink.snapshot()
        self.assertEqual([item.request_ref for item in events], ["two", "three"])
        sink.clear()
        self.assertEqual(len(sink.snapshot()), 0)
        self.assertEqual(len(events), 2)

    def test_event_rejects_invalid_metrics_and_naive_timestamp(self):
        with self.assertRaises(ValueError):
            TelemetryEvent(TelemetryKind.INFERENCE_FAILED, datetime.now())
        with self.assertRaises(ValueError):
            TelemetryEvent(
                TelemetryKind.INFERENCE_FAILED,
                datetime.now(timezone.utc),
                duration_ms=-1,
            )
        with self.assertRaises(ValueError):
            TelemetryEvent(
                TelemetryKind.INFERENCE_FAILED,
                datetime.now(timezone.utc),
                error_code="provider failed with sensitive message",
            )

    def test_queue_and_concurrency_metrics_require_non_negative_integers(self):
        event = TelemetryEvent(
            TelemetryKind.QUEUE_CLAIMED,
            datetime.now(timezone.utc),
            queue_wait_ms=250,
            queue_depth=3,
            active_concurrency=2,
        )
        self.assertEqual(event.queue_wait_ms, 250)
        self.assertEqual(event.queue_depth, 3)
        self.assertEqual(event.active_concurrency, 2)
        for field in ("queue_wait_ms", "queue_depth", "active_concurrency"):
            with self.subTest(field=field):
                with self.assertRaises(ValueError):
                    TelemetryEvent(
                        TelemetryKind.QUEUE_CLAIMED,
                        datetime.now(timezone.utc),
                        **{field: -1},
                    )

    def test_telemetry_sink_failure_does_not_escape(self):
        class BrokenSink:
            def record(self, event):
                raise RuntimeError("diagnostic sink failed")
        record_telemetry(BrokenSink(), self.event("request-safe"))


if __name__ == "__main__":
    unittest.main()
