import io
import json
import tempfile
import unittest
from unittest.mock import patch
from datetime import datetime, timezone
from pathlib import Path

from age_new.artifacts import LocalFilesystemArtifactStorage
from age_new.domain.graph import ScopeRef, ScopeType
from age_new.domain.ids import WorkspaceId
from age_new.persistence import (
    ArtifactBackupPinStore,
    ArtifactMaintenanceDatabase,
    ArtifactMaintenanceError,
    ArtifactMaintenanceLock,
    BackupError,
    BackupIntegrityError,
    SQLiteDatabase,
    create_sqlite_backup,
    restore_sqlite_backup,
    reconcile_sqlite_backup_pin_set,
)


class ArtifactAwareBackupTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.database = SQLiteDatabase(self.root / "source.sqlite3")
        self.database.initialize()
        self.maintenance_database = ArtifactMaintenanceDatabase(self.root / 'maintenance-control.sqlite3')
        self.source_store = LocalFilesystemArtifactStorage(
            self.root / "artifact-source", max_bytes=4096,
        )
        self.backup_store = LocalFilesystemArtifactStorage(
            self.root / "artifact-backup", max_bytes=4096,
        )
        self.target_store = LocalFilesystemArtifactStorage(
            self.root / "artifact-target", max_bytes=4096,
        )
        self.scope = ScopeRef(ScopeType.WORKSPACE, WorkspaceId("workspace-1"))

    def tearDown(self):
        self.temporary.cleanup()

    def register_live_artifact(self, payload=b"backup artifact bytes", *, publish=True):
        reference = None
        if publish:
            reference = self.source_store.put(io.BytesIO(payload))
        else:
            from hashlib import sha256
            from age_new.artifacts import ArtifactRef
            reference = ArtifactRef(sha256(payload).hexdigest(), len(payload))
        with self.database.transaction() as unit:
            unit.artifacts.register_object(
                unit.connection,
                reference,
                media_type="application/octet-stream",
                retention_class="standard",
                created_at=datetime(2026, 12, 25, tzinfo=timezone.utc),
            )
            unit.artifacts.create_reference(
                unit.connection,
                reference,
                owner_type="event",
                owner_id="event-artifact-1",
                scope=self.scope,
                created_at=datetime(2026, 12, 25, tzinfo=timezone.utc),
            )
        return reference

    def test_backup_manifest_is_snapshot_derived_and_bytes_restore_before_database(self):
        reference = self.register_live_artifact()
        backup_path = self.root / "complete-backup.sqlite3"

        metadata = create_sqlite_backup(
            self.database,
            backup_path,
            retention_class="daily",
            artifact_source=self.source_store,
            artifact_backup=self.backup_store,
        )

        self.assertEqual(metadata.artifact_manifest_version, 1)
        self.assertEqual(
            metadata.artifact_manifest,
            ({
                "sha256": reference.sha256,
                "byte_size": reference.byte_size,
                "media_type": "application/octet-stream",
                "created_at": "2026-12-25T00:00:00+00:00",
                "retention_class": "standard",
            },),
        )
        with self.backup_store.open_verified(reference) as stream:
            self.assertEqual(stream.read(), b"backup artifact bytes")

        with self.database.transaction() as unit:
            pin_set = ArtifactBackupPinStore().get_snapshot(
                unit.connection, metadata.snapshot_id,
            )
        self.assertEqual(pin_set.state, "complete")
        self.assertEqual(pin_set.sha256s, (reference.sha256,))

        restored_path = self.root / "restored.sqlite3"
        restored_metadata = restore_sqlite_backup(
            backup_path,
            restored_path,
            artifact_backup=self.backup_store,
            artifact_target=self.target_store,
            maintenance_database=self.maintenance_database,
                maintenance_catalog_database=self.database,
        )
        self.assertEqual(restored_metadata, metadata)
        with self.target_store.open_verified(reference) as stream:
            self.assertEqual(stream.read(), b"backup artifact bytes")

        restored_database = SQLiteDatabase(restored_path)
        restored_database.initialize()
        with restored_database.transaction() as unit:
            object_record = unit.artifacts.get_object(unit.connection, reference.sha256)
            refs = unit.artifacts.list_references_for_object(unit.connection, reference)
            pin_set = ArtifactBackupPinStore().get_snapshot(
                unit.connection, metadata.snapshot_id,
            )
        self.assertEqual(object_record.reference, reference)
        self.assertEqual(len(refs), 1)
        self.assertEqual(pin_set.state, "complete")

    def test_live_references_fail_closed_without_both_artifact_stores(self):
        self.register_live_artifact()
        backup_path = self.root / "must-not-exist.sqlite3"
        with self.assertRaisesRegex(BackupError, "require artifact_source"):
            create_sqlite_backup(
                self.database, backup_path, retention_class="daily",
            )
        self.assertFalse(backup_path.exists())
        with self.database.transaction() as unit:
            row = unit.connection.execute(
                "SELECT state FROM artifact_backup_sets ORDER BY created_at DESC LIMIT 1"
            ).fetchone()
        self.assertEqual(row["state"], "aborted")

    def test_missing_source_bytes_abort_backup_and_release_building_pin(self):
        self.register_live_artifact(publish=False)
        backup_path = self.root / "missing-source.sqlite3"
        with self.assertRaises(BackupIntegrityError):
            create_sqlite_backup(
                self.database,
                backup_path,
                retention_class="daily",
                artifact_source=self.source_store,
                artifact_backup=self.backup_store,
            )
        self.assertFalse(backup_path.exists())
        self.assertFalse(Path(str(backup_path) + ".metadata.json").exists())
        with self.database.transaction() as unit:
            row = unit.connection.execute(
                "SELECT state FROM artifact_backup_sets ORDER BY created_at DESC LIMIT 1"
            ).fetchone()
        self.assertEqual(row["state"], "aborted")

    def test_restore_rejects_manifest_not_matching_snapshot_before_publication(self):
        self.register_live_artifact()
        backup_path = self.root / "tampered-manifest.sqlite3"
        create_sqlite_backup(
            self.database,
            backup_path,
            retention_class="daily",
            artifact_source=self.source_store,
            artifact_backup=self.backup_store,
        )
        sidecar = Path(str(backup_path) + ".metadata.json")
        metadata = json.loads(sidecar.read_text(encoding="utf-8"))
        metadata["artifact_manifest"][0]["sha256"] = "f" * 64
        sidecar.write_text(json.dumps(metadata), encoding="utf-8")

        restored_path = self.root / "must-not-publish.sqlite3"
        with self.assertRaisesRegex(BackupIntegrityError, "does not match"):
            restore_sqlite_backup(
                backup_path,
                restored_path,
                artifact_backup=self.backup_store,
                artifact_target=self.target_store,
                maintenance_database=self.maintenance_database,
                maintenance_catalog_database=self.database,
            )
        self.assertFalse(restored_path.exists())

    def test_restore_missing_backup_object_does_not_publish_database(self):
        self.register_live_artifact()
        backup_path = self.root / "missing-backup-object.sqlite3"
        create_sqlite_backup(
            self.database,
            backup_path,
            retention_class="daily",
            artifact_source=self.source_store,
            artifact_backup=self.backup_store,
        )
        empty_backup_store = LocalFilesystemArtifactStorage(
            self.root / "empty-artifact-backup", max_bytes=4096,
        )
        restored_path = self.root / "restore-with-missing-object.sqlite3"
        with self.assertRaises(BackupIntegrityError):
            restore_sqlite_backup(
                backup_path,
                restored_path,
                artifact_backup=empty_backup_store,
                artifact_target=self.target_store,
                maintenance_database=self.maintenance_database,
                maintenance_catalog_database=self.database,
            )
        self.assertFalse(restored_path.exists())

    def test_reconciliation_completes_verified_backup_after_final_commit_failure(self):
        reference = self.register_live_artifact()
        backup_path = self.root / "reconcile-after-crash.sqlite3"

        with patch(
            "age_new.persistence.backup.ArtifactBackupPinStore.complete_snapshot",
            side_effect=RuntimeError("simulated crash before pin completion"),
        ):
            with self.assertRaisesRegex(RuntimeError, "simulated crash"):
                create_sqlite_backup(
                    self.database,
                    backup_path,
                    retention_class="daily",
                    artifact_source=self.source_store,
                    artifact_backup=self.backup_store,
                )

        self.assertTrue(backup_path.is_file())
        sidecar = Path(str(backup_path) + ".metadata.json")
        metadata = json.loads(sidecar.read_text(encoding="utf-8"))
        with self.database.transaction() as unit:
            before = ArtifactBackupPinStore().get_snapshot(
                unit.connection, metadata["snapshot_id"],
            )
        self.assertEqual(before.state, "building")
        self.assertEqual(before.sha256s, (reference.sha256,))

        reconciled = reconcile_sqlite_backup_pin_set(
            self.database,
            backup_path,
            artifact_backup=self.backup_store,
        )
        self.assertEqual(reconciled.snapshot_id, metadata["snapshot_id"])
        with self.database.transaction() as unit:
            after = ArtifactBackupPinStore().get_snapshot(
                unit.connection, metadata["snapshot_id"],
            )
        self.assertEqual(after.state, "complete")


    def test_artifact_restore_requires_active_database_maintenance_gate(self):
        self.register_live_artifact()
        backup_path = self.root / "maintenance-gate-required.sqlite3"
        create_sqlite_backup(
            self.database, backup_path, retention_class="daily",
            artifact_source=self.source_store, artifact_backup=self.backup_store,
        )
        restored_path = self.root / "restore-without-gate.sqlite3"
        with self.assertRaisesRegex(BackupError, "requires separate maintenance_database"):
            restore_sqlite_backup(
                backup_path, restored_path,
                artifact_backup=self.backup_store, artifact_target=self.target_store,
            )
        self.assertFalse(restored_path.exists())


    def test_external_maintenance_lock_can_cover_restore_and_cutover(self):
        self.register_live_artifact()
        backup_path = self.root / "externally-locked-restore.sqlite3"
        create_sqlite_backup(
            self.database, backup_path, retention_class="daily",
            artifact_source=self.source_store, artifact_backup=self.backup_store,
        )
        lock = ArtifactMaintenanceLock(self.maintenance_database)
        restored_path = self.root / "externally-locked.sqlite3"

        with lock.held(catalog_database=self.database) as owner:
            restore_sqlite_backup(
                backup_path, restored_path,
                artifact_backup=self.backup_store, artifact_target=self.target_store,
                maintenance_database=self.maintenance_database,
                maintenance_catalog_database=self.database, maintenance_owner_id=owner,
            )
            self.assertEqual(lock.current_owner()[0], owner)
            with self.maintenance_database.transaction() as unit:
                with self.assertRaises(ArtifactMaintenanceError):
                    ArtifactMaintenanceLock.assert_unlocked(unit.connection)
            # The caller still owns the gate and can perform its deployment-
            # specific active-store/database cutover before leaving this scope.

        self.assertIsNone(lock.current_owner())

    def test_no_artifact_backup_remains_supported_without_storage_adapters(self):
        backup_path = self.root / "sqlite-only.sqlite3"
        metadata = create_sqlite_backup(
            self.database, backup_path, retention_class="daily",
        )
        self.assertEqual(metadata.artifact_manifest, ())
        restored_path = self.root / "sqlite-only-restored.sqlite3"
        restored = restore_sqlite_backup(backup_path, restored_path)
        self.assertEqual(restored, metadata)


if __name__ == "__main__":
    unittest.main()
