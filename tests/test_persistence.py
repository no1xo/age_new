import sqlite3
import tempfile
from datetime import datetime, timedelta, timezone
import unittest
from pathlib import Path

from age_new.domain import DomainEvent, TaskId, WorkspaceId
from age_new.persistence.migrations import MIGRATIONS
from age_new.persistence import (
    BackupMetadataError,
    SQLiteBackupMetadata,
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

    def test_outbox_delivery_migration_upgrades_existing_v3_database(self):
        legacy_path = Path(self.temp_dir.name) / "legacy-v3.sqlite3"
        connection = sqlite3.connect(legacy_path, isolation_level=None)
        try:
            connection.execute(
                """
                CREATE TABLE schema_migrations (
                    version INTEGER PRIMARY KEY,
                    migration_id TEXT NOT NULL UNIQUE,
                    checksum TEXT NOT NULL,
                    applied_at TEXT NOT NULL
                )
                """
            )
            connection.execute("BEGIN IMMEDIATE")
            for migration in MIGRATIONS[:3]:
                for statement in migration.statements:
                    connection.execute(statement)
                connection.execute(
                    "INSERT INTO schema_migrations(version, migration_id, checksum, applied_at) VALUES (?, ?, ?, ?)",
                    (migration.version, migration.migration_id, migration.checksum, "2026-01-01T00:00:00+00:00"),
                )
            connection.commit()
        finally:
            connection.close()

        upgraded = SQLiteDatabase(legacy_path)
        upgraded.initialize()
        with upgraded.transaction() as unit_of_work:
            columns = {
                row["name"]
                for row in unit_of_work.connection.execute("PRAGMA table_info(outbox)")
            }
            versions = unit_of_work.connection.execute(
                "SELECT COUNT(*) AS count FROM schema_migrations"
            ).fetchone()["count"]
        self.assertTrue({"lease_owner", "lease_token", "lease_until", "next_attempt_at"}.issubset(columns))
        with upgraded.transaction() as unit_of_work:
            checkpoint_columns = {row["name"] for row in unit_of_work.connection.execute("PRAGMA table_info(checkpoints)")}
            operation_columns = {row["name"] for row in unit_of_work.connection.execute("PRAGMA table_info(operations)")}
            sequence_index = unit_of_work.connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index' AND name = ?",
                ("events_task_sequence_unique_idx",),
            ).fetchone()
        self.assertIn("event_sequence", checkpoint_columns)
        self.assertIn("last_event_sequence", operation_columns)
        self.assertIn("policy_decision_ref", operation_columns)
        self.assertIsNotNone(sequence_index)
        self.assertEqual(versions, 19)

    def test_desktop_resource_kind_migration_preserves_existing_leases(self):
        legacy_path = Path(self.temp_dir.name) / "legacy-v18-resource-leases.sqlite3"
        connection = sqlite3.connect(legacy_path, isolation_level=None)
        try:
            connection.execute(
                """
                CREATE TABLE schema_migrations (
                    version INTEGER PRIMARY KEY,
                    migration_id TEXT NOT NULL UNIQUE,
                    checksum TEXT NOT NULL,
                    applied_at TEXT NOT NULL
                )
                """
            )
            connection.execute("BEGIN IMMEDIATE")
            for migration in MIGRATIONS[:18]:
                for statement in migration.statements:
                    connection.execute(statement)
                connection.execute(
                    "INSERT INTO schema_migrations(version, migration_id, checksum, applied_at) VALUES (?, ?, ?, ?)",
                    (migration.version, migration.migration_id, migration.checksum, "2026-01-01T00:00:00+00:00"),
                )
            connection.commit()
            connection.execute("PRAGMA foreign_keys = OFF")
            connection.execute(
                """
                INSERT INTO resource_leases VALUES (
                    'legacy-browser-lease', 'browser:tab:1', 'browser_tab',
                    'workspace-legacy', 'task-legacy', 'agent-legacy',
                    'attempt-legacy', 'execution-legacy', 'shared_read', 1,
                    'active', '2026-01-01T00:00:00+00:00',
                    '2026-01-01T00:00:00+00:00', '2026-01-01T00:05:00+00:00',
                    NULL, 1
                )
                """
            )
        finally:
            connection.close()

        upgraded = SQLiteDatabase(legacy_path)
        upgraded.initialize()
        connection = sqlite3.connect(legacy_path, isolation_level=None)
        try:
            legacy = connection.execute(
                "SELECT resource_kind, resource_id FROM resource_leases WHERE lease_id = ?",
                ("legacy-browser-lease",),
            ).fetchone()
            connection.execute(
                """
                INSERT INTO resource_leases VALUES (
                    'desktop-lease', 'cua-desktop-window:1234:7', 'desktop',
                    'workspace-new', 'task-new', 'agent-new',
                    'attempt-new', 'execution-new', 'exclusive', 1,
                    'active', '2026-01-01T00:00:00+00:00',
                    '2026-01-01T00:00:00+00:00', '2026-01-01T00:05:00+00:00',
                    NULL, 1
                )
                """
            )
            desktop = connection.execute(
                "SELECT resource_kind FROM resource_leases WHERE lease_id = ?",
                ("desktop-lease",),
            ).fetchone()
            migration_count = connection.execute(
                "SELECT COUNT(*) FROM schema_migrations"
            ).fetchone()[0]
            indexes = {
                row[0] for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'index' AND name LIKE 'resource_leases_%'"
                )
            }
            triggers = {
                row[0] for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'trigger' AND name LIKE 'resource_lease_conflict_%'"
                )
            }
        finally:
            connection.close()
        self.assertEqual(legacy, ("browser_tab", "browser:tab:1"))
        self.assertEqual(desktop, ("desktop",))
        self.assertEqual(migration_count, 19)
        self.assertEqual(indexes, {"resource_leases_active_lookup_idx", "resource_leases_owner_idx"})
        self.assertEqual(triggers, {"resource_lease_conflict_insert", "resource_lease_conflict_update"})

    def test_agent_migration_upgrades_existing_v8_database(self):
        legacy_path = Path(self.temp_dir.name) / "legacy-v8.sqlite3"
        connection = sqlite3.connect(legacy_path, isolation_level=None)
        try:
            connection.execute(
                """
                CREATE TABLE schema_migrations (
                    version INTEGER PRIMARY KEY,
                    migration_id TEXT NOT NULL UNIQUE,
                    checksum TEXT NOT NULL,
                    applied_at TEXT NOT NULL
                )
                """
            )
            connection.execute("BEGIN IMMEDIATE")
            for migration in MIGRATIONS[:8]:
                for statement in migration.statements:
                    connection.execute(statement)
                connection.execute(
                    "INSERT INTO schema_migrations(version, migration_id, checksum, applied_at) VALUES (?, ?, ?, ?)",
                    (migration.version, migration.migration_id, migration.checksum, "2026-01-01T00:00:00+00:00"),
                )
            connection.commit()
        finally:
            connection.close()

        upgraded = SQLiteDatabase(legacy_path)
        upgraded.initialize()
        with upgraded.transaction() as unit_of_work:
            tables = {
                row["name"]
                for row in unit_of_work.connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
            version = unit_of_work.connection.execute(
                "SELECT MAX(version) AS version FROM schema_migrations"
            ).fetchone()["version"]
        self.assertIn("agents", tables)
        self.assertEqual(version, 19)

    def test_task_lease_migration_upgrades_existing_v9_database(self):
        legacy_path = Path(self.temp_dir.name) / "legacy-v9.sqlite3"
        connection = sqlite3.connect(legacy_path, isolation_level=None)
        try:
            connection.execute(
                """
                CREATE TABLE schema_migrations (
                    version INTEGER PRIMARY KEY,
                    migration_id TEXT NOT NULL UNIQUE,
                    checksum TEXT NOT NULL,
                    applied_at TEXT NOT NULL
                )
                """
            )
            connection.execute("BEGIN IMMEDIATE")
            for migration in MIGRATIONS[:9]:
                for statement in migration.statements:
                    connection.execute(statement)
                connection.execute(
                    "INSERT INTO schema_migrations(version, migration_id, checksum, applied_at) VALUES (?, ?, ?, ?)",
                    (migration.version, migration.migration_id, migration.checksum, "2026-01-01T00:00:00+00:00"),
                )
            connection.commit()
        finally:
            connection.close()

        upgraded = SQLiteDatabase(legacy_path)
        upgraded.initialize()
        with upgraded.transaction() as unit_of_work:
            tables = {
                row["name"]
                for row in unit_of_work.connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
            version = unit_of_work.connection.execute(
                "SELECT MAX(version) AS version FROM schema_migrations"
            ).fetchone()["version"]
        self.assertIn("task_leases", tables)
        self.assertIn("supervisor_inbox", tables)
        self.assertIn("resource_leases", tables)
        self.assertEqual(version, 19)

    def test_desktop_resource_kind_migration_preserves_existing_leases(self):
        legacy_path = Path(self.temp_dir.name) / "legacy-v18.sqlite3"
        connection = sqlite3.connect(legacy_path, isolation_level=None)
        timestamp = "2026-01-01T00:00:00+00:00"
        try:
            connection.execute(
                """
                CREATE TABLE schema_migrations (
                    version INTEGER PRIMARY KEY,
                    migration_id TEXT NOT NULL UNIQUE,
                    checksum TEXT NOT NULL,
                    applied_at TEXT NOT NULL
                )
                """
            )
            connection.execute("BEGIN IMMEDIATE")
            for migration in MIGRATIONS[:18]:
                for statement in migration.statements:
                    connection.execute(statement)
                connection.execute(
                    "INSERT INTO schema_migrations(version, migration_id, checksum, applied_at) VALUES (?, ?, ?, ?)",
                    (migration.version, migration.migration_id, migration.checksum, timestamp),
                )
            connection.execute(
                """
                INSERT INTO tasks (
                    task_id, workspace_id, state, contract_json, dependencies_json,
                    verifications_json, side_effects_reconciled, created_at, updated_at, version
                ) VALUES ('task-1', 'workspace-1', 'Created', '{}', '[]', '[]', 0, ?, ?, 1)
                """,
                (timestamp, timestamp),
            )
            connection.execute(
                """
                INSERT INTO agents (
                    agent_id, workspace_id, tab_id, conversation_id, state,
                    capability_refs_json, is_primary, parent_agent_id, created_at, updated_at, version
                ) VALUES ('agent-1', 'workspace-1', 'tab-1', 'conversation-1', 'dormant',
                         '[]', 1, NULL, ?, ?, 1)
                """,
                (timestamp, timestamp),
            )
            connection.execute(
                """
                INSERT INTO resource_leases (
                    lease_id, resource_id, resource_kind, workspace_id, task_id, agent_id,
                    attempt_id, execution_session_id, access_mode, fencing_token, status,
                    issued_at, heartbeat_at, expires_at, closed_at, version
                ) VALUES (
                    'lease-1', 'browser:tab-1', 'browser_tab', 'workspace-1', 'task-1',
                    'agent-1', 'attempt-1', 'execution-1', 'exclusive', 1, 'active',
                    ?, ?, '2026-01-01T00:05:00+00:00', NULL, 1
                )
                """,
                (timestamp, timestamp),
            )
            connection.commit()
        finally:
            connection.close()

        upgraded = SQLiteDatabase(legacy_path)
        upgraded.initialize()
        with upgraded.transaction() as unit_of_work:
            preserved = unit_of_work.connection.execute(
                "SELECT resource_kind, resource_id FROM resource_leases WHERE lease_id = 'lease-1'"
            ).fetchone()
            self.assertEqual((preserved["resource_kind"], preserved["resource_id"]), ("browser_tab", "browser:tab-1"))
            unit_of_work.connection.execute(
                """
                INSERT INTO resource_leases (
                    lease_id, resource_id, resource_kind, workspace_id, task_id, agent_id,
                    attempt_id, execution_session_id, access_mode, fencing_token, status,
                    issued_at, heartbeat_at, expires_at, closed_at, version
                ) VALUES (
                    'lease-2', 'desktop:1234:7', 'desktop', 'workspace-1', 'task-1',
                    'agent-1', 'attempt-1', 'execution-1', 'exclusive', 1, 'active',
                    ?, ?, '2026-01-01T00:05:00+00:00', NULL, 1
                )
                """,
                (timestamp, timestamp),
            )
            version = unit_of_work.connection.execute(
                "SELECT MAX(version) AS version FROM schema_migrations"
            ).fetchone()["version"]
        self.assertEqual(version, 19)

    def test_migrations_are_idempotent(self):
        self.database.initialize()
        row = self.query_one("SELECT COUNT(*) AS count FROM schema_migrations")
        self.assertEqual(row["count"], 19)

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
            self.query_one("SELECT event_id FROM events WHERE event_id = ?", (str(event.event_id),))
        )
        self.assertIsNotNone(
            self.query_one("SELECT event_id FROM outbox WHERE event_id = ?", (str(event.event_id),))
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
            self.query_one("SELECT event_id FROM events WHERE event_id = ?", (str(event.event_id),))
        )
        self.assertIsNone(
            self.query_one("SELECT event_id FROM outbox WHERE event_id = ?", (str(event.event_id),))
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

    def test_parent_and_causation_event_references_survive_restart(self):
        task_id = TaskId.new()
        workspace_id = WorkspaceId.new()
        parent = DomainEvent.now(
            event_type="task.created", sequence=1, payload={"state": "Created"},
            task_id=task_id, workspace_id=workspace_id,
        )
        cause = DomainEvent.now(
            event_type="task.lease_expired", sequence=2, payload={"reason": "expired"},
            task_id=task_id, workspace_id=workspace_id,
        )
        child = DomainEvent.now(
            event_type="agent.state_changed", sequence=3,
            payload={"state": "Dormant"},
            task_id=task_id, workspace_id=workspace_id,
            parent_event_id=parent.event_id,
            causation_id=cause.event_id,
        )
        with self.database.transaction() as unit_of_work:
            unit_of_work.append_event(parent)
            unit_of_work.append_event(cause)
            unit_of_work.append_event(child)

        with self.database.transaction() as unit_of_work:
            restored = unit_of_work.events.get(unit_of_work.connection, child.event_id)
        self.assertEqual(restored, child)
        self.assertEqual(restored.parent_event_id, parent.event_id)
        self.assertEqual(restored.causation_id, cause.event_id)

        restarted = SQLiteDatabase(self.database_path)
        restarted.initialize()
        with restarted.transaction() as unit_of_work:
            after_restart = unit_of_work.events.get(
                unit_of_work.connection, child.event_id,
            )
            self.assertEqual(after_restart.parent_event_id, parent.event_id)
            self.assertEqual(after_restart.causation_id, cause.event_id)
            self.assertEqual(
                unit_of_work.events.get(
                    unit_of_work.connection, after_restart.parent_event_id,
                ).event_id,
                parent.event_id,
            )
            self.assertEqual(
                unit_of_work.events.get(
                    unit_of_work.connection, after_restart.causation_id,
                ).event_id,
                cause.event_id,
            )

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

    def test_same_task_causal_reference_requires_lower_sequence(self):
        task_id = TaskId.new()
        workspace_id = WorkspaceId.new()
        parent = DomainEvent.now(
            event_type="task.parent", sequence=2, payload={},
            task_id=task_id, workspace_id=workspace_id,
        )
        child = DomainEvent.now(
            event_type="task.child", sequence=1, payload={},
            task_id=task_id, workspace_id=workspace_id,
            parent_event_id=parent.event_id,
        )
        with self.assertRaisesRegex(ValueError, "earlier sequence in the same Task"):
            with self.database.transaction() as unit_of_work:
                unit_of_work.append_event(parent)
                unit_of_work.append_event(child)
        self.assertIsNone(
            self.query_one(
                "SELECT event_id FROM events WHERE event_id = ?",
                (str(parent.event_id),),
            )
        )

    def test_cross_task_causal_reference_does_not_compare_task_sequences(self):
        workspace_id = WorkspaceId.new()
        parent = DomainEvent.now(
            event_type="task.parent", sequence=9, payload={},
            task_id=TaskId.new(), workspace_id=workspace_id,
        )
        child = DomainEvent.now(
            event_type="task.child", sequence=1, payload={},
            task_id=TaskId.new(), workspace_id=workspace_id,
            parent_event_id=parent.event_id,
        )
        with self.database.transaction() as unit_of_work:
            unit_of_work.append_event(parent)
            unit_of_work.append_event(child)
        with self.database.transaction() as unit_of_work:
            restored = unit_of_work.events.get(unit_of_work.connection, child.event_id)
        self.assertEqual(restored.parent_event_id, parent.event_id)

    def test_task_event_sequence_is_unique(self):
        task_id = TaskId.new()
        first = self.make_event(task_id=task_id, sequence=7)
        second = self.make_event(task_id=task_id, sequence=7)
        with self.assertRaises(sqlite3.IntegrityError):
            with self.database.transaction() as unit_of_work:
                unit_of_work.append_event(first)
                unit_of_work.append_event(second)
        self.assertIsNone(
            self.query_one("SELECT event_id FROM events WHERE event_id = ?", (str(first.event_id),))
        )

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
            self.query_one("SELECT event_id FROM events WHERE event_id = ?", (str(event.event_id),))
        )

    def test_outbox_enqueue_is_idempotent_and_delivery_is_idempotent(self):
        event = self.make_event()
        with self.database.transaction() as unit_of_work:
            unit_of_work.append_event(event)
            self.assertTrue(unit_of_work.enqueue_outbox(event.event_id, "broker"))
            self.assertFalse(unit_of_work.enqueue_outbox(event.event_id, "broker"))
        now = datetime.now(timezone.utc)
        with self.database.transaction() as unit_of_work:
            claimed = unit_of_work.outbox.claim_pending(
                unit_of_work.connection,
                worker_id="worker-a",
                lease_duration=timedelta(seconds=30),
                now=now,
            )
            self.assertEqual(len(claimed), 1)
        with self.database.transaction() as unit_of_work:
            self.assertTrue(
                unit_of_work.outbox.acknowledge(
                    unit_of_work.connection,
                    event.event_id,
                    "broker",
                    lease_token=claimed[0].lease_token,
                    delivered_at=now,
                    now=now,
                )
            )
            self.assertFalse(
                unit_of_work.outbox.acknowledge(
                    unit_of_work.connection,
                    event.event_id,
                    "broker",
                    lease_token=claimed[0].lease_token,
                    delivered_at=now,
                    now=now,
                )
            )
            self.assertEqual(unit_of_work.outbox.list_pending(unit_of_work.connection), ())

    def test_outbox_requires_an_existing_event(self):
        with self.assertRaises(sqlite3.IntegrityError):
            with self.database.transaction() as unit_of_work:
                unit_of_work.enqueue_outbox(DomainEvent.now(
                    event_type="unpersisted", sequence=1, payload={}
                ).event_id, "broker")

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
 
    def test_backup_metadata_requires_canonical_uuid_and_utc_timestamp(self):
        valid = {
            "snapshot_id": "123e4567-e89b-12d3-a456-426614174000",
            "schema_version": len(MIGRATIONS),
            "created_at": "2026-12-25T10:00:00+00:00",
            "integrity_sha256": "a" * 64,
            "artifact_manifest": [],
            "retention_class": "test",
        }
        self.assertEqual(SQLiteBackupMetadata.from_json(valid).snapshot_id, valid["snapshot_id"])

        invalid_uuid = dict(valid, snapshot_id="snapshot-123")
        with self.assertRaisesRegex(BackupMetadataError, "canonical UUID"):
            SQLiteBackupMetadata.from_json(invalid_uuid)

        non_utc_timestamp = dict(valid, created_at="2026-12-25T12:00:00+02:00")
        with self.assertRaisesRegex(BackupMetadataError, "UTC"):
            SQLiteBackupMetadata.from_json(non_utc_timestamp)

    def test_backup_rolls_back_snapshot_when_metadata_publication_fails(self):
        import os
        from unittest.mock import patch
        from age_new.persistence import create_sqlite_backup

        backup_path = Path(self.temp_dir.name) / "publication-failure.sqlite3"
        real_link = os.link
        link_calls = 0

        def fail_metadata_publication(source, destination):
            nonlocal link_calls
            link_calls += 1
            if link_calls == 1:
                return real_link(source, destination)
            raise OSError("simulated metadata publication failure")

        with patch(
            "age_new.persistence.backup.os.link",
            side_effect=fail_metadata_publication,
        ):
            with self.assertRaisesRegex(OSError, "metadata publication"):
                create_sqlite_backup(
                    self.database, backup_path, retention_class="test",
                )

        self.assertEqual(link_calls, 2)
        self.assertFalse(backup_path.exists())
        self.assertFalse(Path(str(backup_path) + ".metadata.json").exists())
        leftovers = [
            path.name for path in Path(self.temp_dir.name).iterdir()
            if path.name.startswith((".age-new-backup-", ".age-new-backup-metadata-"))
        ]
        self.assertEqual(leftovers, [])

    def test_backup_does_not_remove_metadata_created_by_a_concurrent_publisher(self):
        import os
        from unittest.mock import patch
        from age_new.persistence import create_sqlite_backup

        backup_path = Path(self.temp_dir.name) / "racing-publication.sqlite3"
        metadata_path = Path(str(backup_path) + ".metadata.json")
        real_link = os.link
        calls = 0

        def race_metadata_publication(source, destination):
            nonlocal calls
            calls += 1
            if calls == 1:
                return real_link(source, destination)
            Path(destination).write_text("owned by concurrent publisher", encoding="utf-8")
            raise FileExistsError("concurrent metadata publication won")

        with patch("age_new.persistence.backup.os.link", side_effect=race_metadata_publication):
            with self.assertRaises(FileExistsError):
                create_sqlite_backup(self.database, backup_path, retention_class="test")

        self.assertFalse(backup_path.exists())
        self.assertEqual(metadata_path.read_text(encoding="utf-8"), "owned by concurrent publisher")

    def test_online_backup_and_isolated_restore_preserve_committed_state(self):
        from age_new.persistence import create_sqlite_backup, restore_sqlite_backup

        task_id = TaskId.new()
        event = self.make_event(task_id=task_id)
        with self.database.transaction() as unit_of_work:
            unit_of_work.connection.execute(
                "INSERT INTO test_domain_state(task_id, state) VALUES (?, ?)",
                (str(task_id), "Committed"),
            )
            unit_of_work.append_event(event)

        backup_path = Path(self.temp_dir.name) / "snapshot.sqlite3"
        metadata = create_sqlite_backup(
            self.database, backup_path, retention_class="test-retention",
        )
        restored_path = Path(self.temp_dir.name) / "restored.sqlite3"
        restored_metadata = restore_sqlite_backup(backup_path, restored_path)

        self.assertEqual(metadata, restored_metadata)
        restored = SQLiteDatabase(restored_path)
        restored.initialize()
        with restored.transaction() as unit_of_work:
            state = unit_of_work.connection.execute(
                "SELECT state FROM test_domain_state WHERE task_id = ?", (str(task_id),)
            ).fetchone()["state"]
            restored_event = unit_of_work.events.get(unit_of_work.connection, event.event_id)
        self.assertEqual(state, "Committed")
        self.assertEqual(restored_event, event)
        self.assertEqual(metadata.schema_version, len(MIGRATIONS))
        self.assertEqual(metadata.artifact_manifest, ())

    def test_backup_and_restore_fsync_published_directory_entries(self):
        from unittest.mock import patch
        from age_new.persistence import create_sqlite_backup, restore_sqlite_backup
        from age_new.persistence import backup as backup_module

        backup_path = Path(self.temp_dir.name) / "durable-snapshot.sqlite3"
        restore_path = Path(self.temp_dir.name) / "durable-restore.sqlite3"
        real_fsync_directory = backup_module._fsync_directory
        synced_directories = []

        def record_directory_sync(directory):
            synced_directories.append(Path(directory))
            return real_fsync_directory(directory)

        with patch.object(backup_module, "_fsync_directory", side_effect=record_directory_sync):
            create_sqlite_backup(self.database, backup_path, retention_class="test")
            restore_sqlite_backup(backup_path, restore_path)

        self.assertEqual(synced_directories, [Path(self.temp_dir.name), Path(self.temp_dir.name)])
        self.assertTrue(backup_path.is_file())
        self.assertTrue(Path(str(backup_path) + ".metadata.json").is_file())
        self.assertTrue(restore_path.is_file())

    def test_backup_rejects_uninitialized_database_and_existing_destination(self):
        from age_new.persistence import create_sqlite_backup

        uninitialized = SQLiteDatabase(Path(self.temp_dir.name) / "uninitialized.sqlite3")
        with self.assertRaisesRegex(Exception, "initialize"):
            create_sqlite_backup(
                uninitialized, Path(self.temp_dir.name) / "unused.sqlite3",
                retention_class="test",
            )
        target = Path(self.temp_dir.name) / "existing.sqlite3"
        target.write_bytes(b"do-not-overwrite")
        with self.assertRaises(FileExistsError):
            create_sqlite_backup(self.database, target, retention_class="test")
        self.assertEqual(target.read_bytes(), b"do-not-overwrite")

    def test_restore_rejects_tampered_backup_before_creating_destination(self):
        from age_new.persistence import (
            BackupIntegrityError, create_sqlite_backup, restore_sqlite_backup,
        )

        backup_path = Path(self.temp_dir.name) / "tamper.sqlite3"
        create_sqlite_backup(self.database, backup_path, retention_class="test")
        with backup_path.open("ab") as stream:
            stream.write(b"tamper")
        destination = Path(self.temp_dir.name) / "must-not-exist.sqlite3"
        with self.assertRaises(BackupIntegrityError):
            restore_sqlite_backup(backup_path, destination)
        self.assertFalse(destination.exists())

    def test_restore_rejects_metadata_schema_mismatch(self):
        import json
        from age_new.persistence import (
            BackupIntegrityError, create_sqlite_backup, restore_sqlite_backup,
        )

        backup_path = Path(self.temp_dir.name) / "schema-mismatch.sqlite3"
        create_sqlite_backup(self.database, backup_path, retention_class="test")
        metadata_path = Path(str(backup_path) + ".metadata.json")
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        metadata["schema_version"] += 1
        metadata_path.write_text(json.dumps(metadata), encoding="utf-8")
        destination = Path(self.temp_dir.name) / "schema-mismatch-restore.sqlite3"
        with self.assertRaises(BackupIntegrityError):
            restore_sqlite_backup(backup_path, destination)
        self.assertFalse(destination.exists())

    def test_restore_never_overwrites_an_existing_database(self):
        from age_new.persistence import create_sqlite_backup, restore_sqlite_backup

        backup_path = Path(self.temp_dir.name) / "no-overwrite.sqlite3"
        create_sqlite_backup(self.database, backup_path, retention_class="test")
        destination = Path(self.temp_dir.name) / "existing-restore.sqlite3"
        destination.write_bytes(b"preserve")
        with self.assertRaises(FileExistsError):
            restore_sqlite_backup(backup_path, destination)
        self.assertEqual(destination.read_bytes(), b"preserve")
 
    def test_backup_rejects_foreign_key_violations(self):
        from age_new.persistence import BackupIntegrityError, create_sqlite_backup

        connection = sqlite3.connect(self.database_path)
        try:
            connection.execute("PRAGMA foreign_keys = OFF")
            connection.execute("CREATE TABLE backup_parent (id INTEGER PRIMARY KEY)")
            connection.execute(
                "CREATE TABLE backup_child (parent_id INTEGER REFERENCES backup_parent(id))"
            )
            connection.execute("INSERT INTO backup_child(parent_id) VALUES (404)")
            connection.commit()
        finally:
            connection.close()

        with self.assertRaisesRegex(BackupIntegrityError, "foreign_key_check"):
            create_sqlite_backup(
                self.database, Path(self.temp_dir.name) / "foreign-key-invalid.sqlite3",
                retention_class="test",
            )


if __name__ == "__main__":
    unittest.main()
