"""Transactional catalog and owner-reference lifecycle for artifacts."""
import sqlite3
import tempfile
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
import unittest
from uuid import uuid4

from age_new.artifacts import ArtifactRef
from age_new.domain.events import DomainEvent
from age_new.domain.graph import ScopeRef, ScopeType
from age_new.domain.ids import WorkspaceId
from age_new.persistence import (
    ArtifactCatalogConflict,
    ArtifactObjectState,
    SQLiteDatabase,
)
from age_new.persistence.migrations import MIGRATIONS


class ArtifactCatalogTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.path = Path(self.temporary.name) / "catalog.sqlite3"
        self.database = SQLiteDatabase(self.path)
        self.database.initialize()
        self.now = datetime(2026, 12, 25, tzinfo=timezone.utc)
        self.artifact = ArtifactRef(sha256(b"catalog bytes").hexdigest(), 13)
        self.scope = ScopeRef(ScopeType.WORKSPACE, WorkspaceId("workspace-1"))

    def tearDown(self):
        self.temporary.cleanup()

    def register(self, unit, reference=None, retention_class="standard"):
        return unit.artifacts.register_object(
            unit.connection,
            reference or self.artifact,
            media_type="application/octet-stream",
            retention_class=retention_class,
            created_at=self.now,
        )

    def create_reference(self, unit, *, owner_id="event-1", scope=None):
        return unit.artifacts.create_reference(
            unit.connection,
            self.artifact,
            owner_type="event",
            owner_id=owner_id,
            scope=scope or self.scope,
            created_at=self.now,
        )

    def test_register_object_and_create_scoped_reference_in_one_uow(self):
        event = DomainEvent.now(
            event_type="artifact.payload_created",
            sequence=1,
            payload_ref=self.artifact.uri,
            workspace_id=WorkspaceId("workspace-1"),
        )
        with self.database.transaction() as unit:
            obj = self.register(unit)
            unit.append_event(event)
            references = unit.artifacts.list_references_for_object(
                unit.connection, self.artifact,
            )
            reference, = references

            self.assertEqual(obj.state, ArtifactObjectState.AVAILABLE)
            self.assertEqual(obj.reference, self.artifact)
            self.assertEqual(reference.artifact, self.artifact)
            self.assertEqual(reference.owner_type, "event")
            self.assertEqual(reference.owner_id, str(event.event_id))
            self.assertEqual(reference.purpose, "event_payload")
            self.assertEqual(reference.scope, self.scope)
            self.assertIsNone(reference.revoked_at)

        with self.database.transaction() as unit:
            persisted = unit.artifacts.get_reference(unit.connection, reference.reference_id)
            self.assertEqual(persisted, reference)

    def test_duplicate_active_owner_reference_is_idempotent(self):
        with self.database.transaction() as unit:
            self.register(unit)
            first = self.create_reference(unit)
            second = self.create_reference(unit)

        self.assertEqual(first.reference_id, second.reference_id)

    def test_same_owner_reference_cannot_change_scope_silently(self):
        other_scope = ScopeRef(ScopeType.WORKSPACE, WorkspaceId("workspace-2"))
        with self.database.transaction() as unit:
            self.register(unit)
            self.create_reference(unit)
            with self.assertRaises(ArtifactCatalogConflict):
                self.create_reference(unit, scope=other_scope)

    def test_revocation_is_one_way_and_new_reference_gets_new_identity(self):
        with self.database.transaction() as unit:
            self.register(unit)
            first = self.create_reference(unit)
            revoked = unit.artifacts.revoke_reference(
                unit.connection, first.reference_id, revoked_at=self.now,
            )
            repeated = unit.artifacts.revoke_reference(
                unit.connection, first.reference_id,
                revoked_at=datetime(2026, 12, 26, tzinfo=timezone.utc),
            )
            second = self.create_reference(unit)

            self.assertEqual(revoked.revoked_at, self.now)
            self.assertEqual(repeated.revoked_at, self.now)
            self.assertNotEqual(first.reference_id, second.reference_id)
            active = unit.artifacts.list_references_for_object(
                unit.connection, self.artifact,
            )
            history = unit.artifacts.list_references_for_object(
                unit.connection, self.artifact, include_revoked=True,
            )

        self.assertEqual(tuple(item.reference_id for item in active), (second.reference_id,))
        self.assertEqual(len(history), 2)

    def test_owner_revocation_is_idempotent_and_scoped_to_owner(self):
        with self.database.transaction() as unit:
            self.register(unit)
            first = self.create_reference(unit, owner_id="event-1")
            second = self.create_reference(unit, owner_id="event-2")
            revoked_count = unit.artifacts.revoke_references_for_owner(
                unit.connection, owner_type="event", owner_id="event-1",
                revoked_at=self.now,
            )
            repeated_count = unit.artifacts.revoke_references_for_owner(
                unit.connection, owner_type="event", owner_id="event-1",
                revoked_at=self.now,
            )
            active = unit.artifacts.list_references_for_object(
                unit.connection, self.artifact,
            )

        self.assertEqual(revoked_count, 1)
        self.assertEqual(repeated_count, 0)
        self.assertEqual(tuple(item.reference_id for item in active), (second.reference_id,))
        self.assertNotEqual(first.reference_id, second.reference_id)

    def test_catalog_and_owner_reference_roll_back_with_outer_uow(self):
        with self.assertRaisesRegex(RuntimeError, "abort transaction"):
            with self.database.transaction() as unit:
                self.register(unit)
                event = DomainEvent.now(
                    event_type="artifact.payload_created",
                    sequence=1,
                    payload_ref=self.artifact.uri,
                    workspace_id=WorkspaceId("workspace-1"),
                )
                unit.append_event(event)
                self.create_reference(unit, owner_id=str(event.event_id))
                raise RuntimeError("abort transaction")

        with self.database.transaction() as unit:
            self.assertIsNone(unit.artifacts.get_object(unit.connection, self.artifact.sha256))
            rows = unit.artifacts.list_references_for_object(unit.connection, self.artifact)
            events = unit.connection.execute(
                "SELECT COUNT(*) AS count FROM events"
            ).fetchone()["count"]
        self.assertEqual(rows, ())
        self.assertEqual(events, 0)

    def test_reference_requires_available_registered_object_and_known_owner(self):
        with self.database.transaction() as unit:
            with self.assertRaises(KeyError):
                self.create_reference(unit)
            self.register(unit)
            with self.assertRaises(ValueError):
                unit.artifacts.create_reference(
                    unit.connection, self.artifact,
                    owner_type="arbitrary", owner_id="event-1", scope=self.scope,
                )
            with self.assertRaises(ValueError):
                unit.artifacts.create_reference(
                    unit.connection, self.artifact,
                    owner_type="event", owner_id="../unsafe", scope=self.scope,
                )
            unit.connection.execute(
                "UPDATE artifact_objects SET state = 'purge_pending' WHERE sha256 = ?",
                (self.artifact.sha256,),
            )
            with self.assertRaises(ArtifactCatalogConflict):
                self.create_reference(unit)

    def test_reupload_can_reactivate_purged_catalog_identity(self):
        with self.database.transaction() as unit:
            self.register(unit)
            unit.connection.execute(
                "UPDATE artifact_objects SET state = 'purge_pending' WHERE sha256 = ?",
                (self.artifact.sha256,),
            )
            job_id = str(uuid4())
            unit.connection.execute(
                "INSERT INTO artifact_purge_jobs(job_id, sha256, state, created_at) VALUES (?, ?, 'claimed', ?)",
                (job_id, self.artifact.sha256, self.now.isoformat()),
            )
            unit.connection.execute(
                "UPDATE artifact_purge_jobs SET state = 'deleting', deletion_started_at = ? WHERE job_id = ?",
                (self.now.isoformat(), job_id),
            )
            unit.connection.execute(
                "UPDATE artifact_objects SET state = 'purged' WHERE sha256 = ?",
                (self.artifact.sha256,),
            )
            unit.connection.execute(
                "UPDATE artifact_purge_jobs SET state = 'completed', completed_at = ? WHERE job_id = ?",
                (self.now.isoformat(), job_id),
            )
            restored = self.register(unit)

        self.assertEqual(restored.state, ArtifactObjectState.AVAILABLE)
        self.assertEqual(restored.created_at, self.now)

    def test_object_metadata_and_reference_identity_are_immutable(self):
        with self.database.transaction() as unit:
            self.register(unit)
            reference = self.create_reference(unit)
            with self.assertRaises(sqlite3.IntegrityError):
                unit.connection.execute(
                    "UPDATE artifact_objects SET byte_size = byte_size + 1 WHERE sha256 = ?",
                    (self.artifact.sha256,),
                )
            with self.assertRaises(sqlite3.IntegrityError):
                unit.connection.execute(
                    "UPDATE artifact_references SET owner_id = 'event-2' WHERE reference_id = ?",
                    (str(reference.reference_id),),
                )
            with self.assertRaises(sqlite3.IntegrityError):
                unit.connection.execute(
                    "DELETE FROM artifact_references WHERE reference_id = ?",
                    (str(reference.reference_id),),
                )

    def test_catalog_writes_require_an_active_transaction(self):
        connection = sqlite3.connect(self.path)
        try:
            with self.assertRaises(RuntimeError):
                from age_new.persistence.artifact_catalog import ArtifactCatalog
                ArtifactCatalog().register_object(
                    connection, self.artifact,
                    media_type="application/octet-stream",
                    retention_class="standard",
                )
        finally:
            connection.close()

    def test_schema_v13_upgrades_to_artifact_catalog_v14(self):
        legacy_path = Path(self.temporary.name) / "legacy-v13.sqlite3"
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
            for migration in MIGRATIONS[:-1]:
                for statement in migration.statements:
                    connection.execute(statement)
                connection.execute(
                    """
                    INSERT INTO schema_migrations(version, migration_id, checksum, applied_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    (
                        migration.version, migration.migration_id,
                        migration.checksum, "2026-01-01T00:00:00+00:00",
                    ),
                )
            connection.commit()
        finally:
            connection.close()

        upgraded = SQLiteDatabase(legacy_path)
        upgraded.initialize()
        with upgraded.transaction() as unit:
            version = unit.connection.execute(
                "SELECT MAX(version) AS version FROM schema_migrations"
            ).fetchone()["version"]
            tables = {
                row["name"] for row in unit.connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }

        self.assertEqual(version, 18)
        self.assertIn("artifact_objects", tables)
        self.assertIn("artifact_references", tables)

    def test_active_reference_prevents_object_from_entering_purge_pending(self):
        with self.database.transaction() as unit:
            self.register(unit)
            self.create_reference(unit)
            with self.assertRaises(sqlite3.IntegrityError):
                unit.connection.execute(
                    "UPDATE artifact_objects SET state = 'purge_pending' WHERE sha256 = ?",
                    (self.artifact.sha256,),
                )

    def test_object_identity_rejects_conflicting_size_media_type_and_retention(self):
        with self.database.transaction() as unit:
            self.register(unit)
            with self.assertRaises(ArtifactCatalogConflict):
                self.register(
                    unit,
                    ArtifactRef(self.artifact.sha256, self.artifact.byte_size + 1),
                )
            with self.assertRaises(ArtifactCatalogConflict):
                unit.artifacts.register_object(
                    unit.connection, self.artifact,
                    media_type="text/plain", retention_class="standard",
                )
            with self.assertRaises(ArtifactCatalogConflict):
                unit.artifacts.register_object(
                    unit.connection, self.artifact,
                    media_type="application/octet-stream", retention_class="long-term",
                )

    def test_sha256_event_append_requires_registered_object_and_rolls_back_event(self):
        event = DomainEvent.now(
            event_type="artifact.payload_created",
            sequence=1,
            payload_ref=self.artifact.uri,
            workspace_id=WorkspaceId("workspace-1"),
        )
        with self.database.transaction() as unit:
            with self.assertRaises(KeyError):
                unit.append_event(event)
            count = unit.connection.execute(
                "SELECT COUNT(*) AS count FROM events WHERE event_id = ?",
                (str(event.event_id),),
            ).fetchone()["count"]
        self.assertEqual(count, 0)


if __name__ == "__main__":
    unittest.main()
