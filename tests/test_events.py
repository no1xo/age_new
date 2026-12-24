import unittest
from datetime import datetime, timezone

from age_new.domain import DomainEvent, EventId, TaskId


class DomainEventTests(unittest.TestCase):
    def test_event_requires_exactly_one_payload_source(self):
        common = {
            "event_id": EventId.new(),
            "event_type": "task.created",
            "schema_version": 1,
            "timestamp": datetime.now(timezone.utc),
            "sequence": 1,
        }
        with self.assertRaises(ValueError):
            DomainEvent(**common)
        with self.assertRaises(ValueError):
            DomainEvent(**common, payload={}, payload_ref="artifact:1")

    def test_event_freezes_payload_and_normalizes_timestamp(self):
        payload = {"nested": {"value": 1}}
        event = DomainEvent(
            EventId.new(),
            "task.created",
            1,
            datetime(2026, 1, 1, tzinfo=timezone.utc),
            1,
            payload=payload,
            task_id=TaskId.new(),
        )
        payload["nested"]["value"] = 2
        self.assertEqual(event.payload["nested"]["value"], 1)
        with self.assertRaises(TypeError):
            event.payload["new"] = "no"

    def test_event_rejects_invalid_schema_and_sequence(self):
        common = {
            "event_id": EventId.new(),
            "event_type": "x",
            "timestamp": datetime.now(timezone.utc),
            "payload": {},
        }
        with self.assertRaises(ValueError):
            DomainEvent(**common, schema_version=0, sequence=1)
        with self.assertRaises(ValueError):
            DomainEvent(**common, schema_version=1, sequence=0)

    def test_event_rejects_naive_time_and_non_json_payload(self):
        common = {
            "event_id": EventId.new(),
            "event_type": "x",
            "schema_version": 1,
            "sequence": 1,
        }
        with self.assertRaises(ValueError):
            DomainEvent(**common, timestamp=datetime(2026, 1, 1), payload={})
        with self.assertRaises(TypeError):
            DomainEvent(
                **common,
                timestamp=datetime.now(timezone.utc),
                payload={"bad": object()},
            )


if __name__ == "__main__":
    unittest.main()
