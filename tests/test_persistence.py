import sqlite3
import tempfile
import unittest
from pathlib import Path

from age_new.domain import DomainEvent, TaskId, WorkspaceId
from age_new.persistence import (
    EventStore,
    MigrationIntegrityError,
    OutboxRepository,
    SchemaVersionError,
    SQLiteDatabase,
)


class SQLitePersistenceTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.database_path = Path(self.temp_dir.name) / "age_new.sqlite3"
        self.database = SQLiteDatabase(self.database_path)
        self.database.initialize()
        with self.database.transaction() as unit_of_work:
            unit_of_work.connection.execute(
                "CREATE TABLE test_domain_state (task_id TEXT PRIMARY KEY, state TEXT NOT NULL)"
            )

    def tearDown(self):
        self.temp_dir.cleanup()

    def make_event(self, *, task_id=None, sequence=1):
        return DomainEvent.now(
            event_type="task.state_changed",
            sequence=sequence,
            payload={"state": "Running", "details": {"attempt": 1}},
            task_id=task_id or TaskId.new(),
            workspace_id=WorkspaceId.new(),
        )

    def query_one(self, sql, parameters=()):
        with self.database.transaction() as unit_of_work:
            return unit_of_work.connection.execute(sql, parameters).fetchone()

    def test_migrations_are_idempotent(self):
        self.database.initialize()
        row = self.query_one("SELECT COUNT(*) AS count FROM schema_migrations")
        self.assertEqual(row["count"], 2)

    def test_domain_state_event_and_outbox_commit_together(self):
        task_id = TaskId.new()
        event = self.make_event(task_id=task_id)
        with self.database.transaction() as unit_of_work:
            unit_of_work.connection.execute(
                "INSERT INTO test_domain_state(task_id, state) VALUES (?, ?)",
                (str(task_id), "Running"),
            )
            unit_of_work.append_event(event)
            self.assertTrue(unit_of_work.enqueue_outbox(event.event_id, "event-bus"))

        self.assertEqual(
            self.query_one(
                "SELECT state FROM test_domain_state WHERE task_id = ?", (str(task_id),)
            )["state"],
            "Running",
        )
        self.assertIsNotNone(
            self.query_one(
                "SELECT event_id FROM events WHERE event_id = ?", (str(event.event_id),)
            )
        )
        self.assertIsNotNone(
            self.query_one(
                "SELECT event_id FROM outbox WHERE event_id = ?", (str(event.event_id),)
            )
        )

    def test_domain_state_event_and_outbox_roll_back_together(self):
        task_id = TaskId.new()
        event = self.make_event(task_id=task_id)
        with self.assertRaisesRegex(RuntimeError, "abort transaction"):
            with self.database.transaction() as unit_of_work:
                unit_of_work.connection.execute(
                    "INSERT INTO test_domain_state(task_id, state) VALUES (?, ?)",
                    (str(task_id), "Running"),
                )
                unit_of_work.append_event(event)
                unit_of_work.enqueue_outbox(event.event_id, "event-bus")
                raise RuntimeError("abort transaction")

        self.assertIsNone(
            self.query_one(
                "SELECT task_id FROM test_domain_state WHERE task_id = ?", (str(task_id),)
            )
        )
        self.assertIsNone(
            self.query_one(
                "SELECT event_id FROM events WHERE event_id = ?", (str(event.event_id),)
            )
        )
        self.assertIsNone(
            self.query_one(
                "SELECT event_id FROM outbox WHERE event_id = ?", (str(event.event_id),)
            )
        )

    def test_event_round_trip_preserves_payload_and_identity(self):
        task_id = TaskId.new()
        event = self.make_event(task_id=task_id)
        with self.database.transaction() as unit_of_work:
            unit_of_work.append_event(event)
        with self.database.transaction() as unit_of_work:
            restored = unit_of_work.events.get(unit_of_work.connection, event.event_id)
        self.assertEqual(restored, event)
        self.assertEqual(restored.task_id, task_id)
        self.assertEqual(restored.payload["details"]["attempt"], 1)

    def test_event_and_outbox_writes_require_a_transaction(self):
        event = self.make_event()
        connection = self.database._connect()
        try:
            with self.assertRaises(RuntimeError):
                EventStore().append(connection, event)
            with self.assertRaises(RuntimeError):
                OutboxRepository().enqueue(connection, event.event_id, "broker")
        finally:
            connection.close()

    def test_task_event_query_orders_by_sequence(self):
        task_id = TaskId.new()
        later = self.make_event(task_id=task_id, sequence=2)
        earlier = self.make_event(task_id=task_id, sequence=1)
        with self.database.transaction() as unit_of_work:
            unit_of_work.append_event(later)
            unit_of_work.append_event(earlier)
        with self.database.transaction() as unit_of_work:
            events = unit_of_work.events.list_for_task(
                unit_of_work.connection, task_id, after_sequence=0, limit=10
            )
        self.assertEqual([event.sequence for event in events], [1, 2])
        self.assertEqual(len(events), 2)

    def test_event_history_is_append_only(self):
        event = self.make_event()
        with self.database.transaction() as unit_of_work:
            unit_of_work.append_event(event)
        with self.assertRaises(sqlite3.IntegrityError):
            with self.database.transaction() as unit_of_work:
                unit_of_work.connection.execute(
                    "UPDATE events SET event_type = 'rewritten' WHERE event_id = ?",
                    (str(event.event_id),),
                )
        with self.assertRaises(sqlite3.IntegrityError):
            with self.database.transaction() as unit_of_work:
                unit_of_work.connection.execute(
                    "DELETE FROM events WHERE event_id = ?", (str(event.event_id),)
                )

    def test_duplicate_event_id_is_rejected(self):
        event = self.make_event()
        with self.assertRaises(sqlite3.IntegrityError):
            with self.database.transaction() as unit_of_work:
                unit_of_work.append_event(event)
                unit_of_work.append_event(event)
        self.assertIsNone(
            self.query_one(
                "SELECT event_id FROM events WHERE event_id = ?", (str(event.event_id),)
            )
        )

    def test_outbox_enqueue_is_idempotent_and_delivery_is_idempotent(self):
        event = self.make_event()
        with self.database.transaction() as unit_of_work:
            unit_of_work.append_event(event)
            self.assertTrue(unit_of_work.enqueue_outbox(event.event_id, "broker"))
            self.assertFalse(unit_of_work.enqueue_outbox(event.event_id, "broker"))
        with self.database.transaction() as unit_of_work:
            self.assertTrue(
                unit_of_work.outbox.mark_delivered(
                    unit_of_work.connection, event.event_id, "broker"
                )
            )
            self.assertFalse(
                unit_of_work.outbox.mark_delivered(
                    unit_of_work.connection, event.event_id, "broker"
                )
            )
            self.assertEqual(unit_of_work.outbox.list_pending(unit_of_work.connection), ())

    def test_outbox_requires_an_existing_event(self):
        with self.assertRaises(sqlite3.IntegrityError):
            with self.database.transaction() as unit_of_work:
                unit_of_work.enqueue_outbox(
                    DomainEvent.now(
                        event_type="unpersisted", sequence=1, payload={}
                    ).event_id,
                    "broker",
                )

    def test_applied_migration_checksum_mismatch_fails_closed(self):
        connection = self.database._connect()
        try:
            connection.execute("UPDATE schema_migrations SET checksum = 'tampered'")
        finally:
            connection.close()
        with self.assertRaises(MigrationIntegrityError):
            SQLiteDatabase(self.database_path).initialize()

    def test_unknown_older_schema_version_fails_closed(self):
        connection = self.database._connect()
        try:
            connection.execute(
                "INSERT INTO schema_migrations(version, migration_id, checksum, applied_at) VALUES (?, ?, ?, ?)",
                (0, "unknown-zero", "unknown-checksum", "2026-01-01T00:00:00+00:00"),
            )
        finally:
            connection.close()
        with self.assertRaises(MigrationIntegrityError):
            SQLiteDatabase(self.database_path).initialize()

    def test_unknown_future_schema_version_fails_closed(self):
        connection = self.database._connect()
        try:
            connection.execute(
                "INSERT INTO schema_migrations(version, migration_id, checksum, applied_at) VALUES (?, ?, ?, ?)",
                (99, "future", "future-checksum", "2026-01-01T00:00:00+00:00"),
            )
        finally:
            connection.close()
        with self.assertRaises(SchemaVersionError):
            SQLiteDatabase(self.database_path).initialize()


if __name__ == "__main__":
    unittest.main()
