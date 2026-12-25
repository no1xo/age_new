import io
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from age_new.artifacts import LocalFilesystemArtifactStorage
from age_new.domain.graph import ScopeRef, ScopeType
from age_new.domain.ids import WorkspaceId
from age_new.persistence import (
    ArtifactBackupPinStore,
    ArtifactMaintenanceDatabase,
    ArtifactMaintenanceError,
    ArtifactMaintenanceLock,
    ArtifactObjectState,
    ArtifactPurgeWorker,
    SQLiteDatabase,
)


class ArtifactPurgeWorkerTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.database = SQLiteDatabase(self.root / "purge.sqlite3")
        self.database.initialize()
        self.maintenance_database = ArtifactMaintenanceDatabase(self.root / 'maintenance-control.sqlite3')
        self.storage = LocalFilesystemArtifactStorage(
            self.root / "objects", max_bytes=4096,
        )
        self.now = datetime(2027, 1, 10, tzinfo=timezone.utc)
        self.created_at = datetime(2026, 12, 1, tzinfo=timezone.utc)
        self.scope = ScopeRef(ScopeType.WORKSPACE, WorkspaceId("workspace-1"))
        self.worker = ArtifactPurgeWorker(
            self.database,
            self.storage,
            retention_periods={"standard": timedelta(days=10)},
            maintenance_database=self.maintenance_database,
        )

    def tearDown(self):
        self.temporary.cleanup()

    def register(self, payload: bytes, *, reference=False):
        artifact = self.storage.put(io.BytesIO(payload))
        with self.database.transaction() as unit:
            unit.artifacts.register_object(
                unit.connection,
                artifact,
                media_type="application/octet-stream",
                retention_class="standard",
                created_at=self.created_at,
            )
            if reference:
                unit.artifacts.create_reference(
                    unit.connection,
                    artifact,
                    owner_type="event",
                    owner_id="event-" + artifact.sha256[:12],
                    scope=self.scope,
                    created_at=self.created_at,
                )
        return artifact

    def object_path(self, artifact):
        return self.storage._object_path(artifact.sha256, create_directories=False)

    def state(self, artifact):
        with self.database.transaction() as unit:
            obj = unit.artifacts.get_object(unit.connection, artifact.sha256)
            job = unit.connection.execute(
                "SELECT state FROM artifact_purge_jobs WHERE sha256 = ? ORDER BY created_at DESC LIMIT 1",
                (artifact.sha256,),
            ).fetchone()
        return obj.state, (job["state"] if job else None)

    def test_expired_unreferenced_object_is_verified_and_purged(self):
        artifact = self.register(b"expired bytes")
        result = self.worker.run_once(now=self.now)

        self.assertEqual(result.newly_claimed, 1)
        self.assertEqual(result.purged, 1)
        self.assertEqual(result.failed, ())
        self.assertFalse(self.object_path(artifact).exists())
        self.assertEqual(self.state(artifact), (ArtifactObjectState.PURGED, "completed"))

    def test_active_reference_prevents_claim_and_physical_deletion(self):
        artifact = self.register(b"still referenced", reference=True)
        result = self.worker.run_once(now=self.now)

        self.assertEqual(result.newly_claimed, 0)
        self.assertEqual(result.purged, 0)
        self.assertTrue(self.object_path(artifact).is_file())
        self.assertEqual(self.state(artifact), (ArtifactObjectState.AVAILABLE, None))

    def test_retained_backup_pin_prevents_claim(self):
        artifact = self.register(b"backup retained", reference=True)
        snapshot_id = "123e4567-e89b-12d3-a456-426614174101"
        with self.database.transaction() as unit:
            ArtifactBackupPinStore().begin_snapshot(unit.connection, snapshot_id)
            unit.artifacts.revoke_references_for_owner(
                unit.connection,
                owner_type="event",
                owner_id="event-" + artifact.sha256[:12],
                revoked_at=self.now,
            )
            ArtifactBackupPinStore().complete_snapshot(unit.connection, snapshot_id)

        result = self.worker.run_once(now=self.now)
        self.assertEqual(result.newly_claimed, 0)
        self.assertTrue(self.object_path(artifact).is_file())
        self.assertEqual(self.state(artifact), (ArtifactObjectState.AVAILABLE, None))

    def test_corrupt_bytes_fail_before_deletion_intent_and_remain_pending(self):
        artifact = self.register(b"integrity protected")
        self.object_path(artifact).write_bytes(b"corrupt")
        result = self.worker.run_once(now=self.now)

        self.assertEqual(result.newly_claimed, 1)
        self.assertEqual(result.purged, 0)
        self.assertEqual(len(result.failed), 1)
        self.assertEqual(self.state(artifact), (ArtifactObjectState.PURGE_PENDING, "claimed"))
        self.assertTrue(self.object_path(artifact).exists())

    def test_hardlinked_object_is_retained_for_manual_reconciliation(self):
        artifact = self.register(b"hardlinked object")
        external_link = self.root / "external-hardlink"
        os.link(self.object_path(artifact), external_link)

        result = self.worker.run_once(now=self.now)
        self.assertEqual(result.purged, 0)
        self.assertEqual(len(result.failed), 1)
        self.assertEqual(self.state(artifact), (ArtifactObjectState.PURGE_PENDING, "deleting"))
        self.assertTrue(self.object_path(artifact).is_file())
        self.assertTrue(external_link.is_file())

        external_link.unlink()
        retried = self.worker.run_once(now=self.now + timedelta(minutes=1))
        self.assertEqual(retried.purged, 1)
        self.assertFalse(self.object_path(artifact).exists())

    def test_missing_bytes_before_deletion_intent_are_not_marked_purged(self):
        artifact = self.register(b"missing unexpectedly")
        self.object_path(artifact).unlink()
        result = self.worker.run_once(now=self.now)

        self.assertEqual(result.purged, 0)
        self.assertEqual(len(result.failed), 1)
        self.assertEqual(self.state(artifact), (ArtifactObjectState.PURGE_PENDING, "claimed"))

    def test_retry_completes_after_crash_between_unlink_and_catalog_commit(self):
        artifact = self.register(b"crash after unlink")
        original_delete = self.storage.delete_verified

        def delete_then_crash(reference):
            original_delete(reference)
            raise RuntimeError("simulated process interruption")

        with patch.object(self.storage, "delete_verified", side_effect=delete_then_crash):
            first = self.worker.run_once(now=self.now)
        self.assertEqual(first.purged, 0)
        self.assertEqual(self.state(artifact), (ArtifactObjectState.PURGE_PENDING, "deleting"))
        self.assertFalse(self.object_path(artifact).exists())

        second = self.worker.run_once(now=self.now + timedelta(minutes=1))
        self.assertEqual(second.purged, 1)
        self.assertEqual(second.failed, ())
        self.assertEqual(self.state(artifact), (ArtifactObjectState.PURGED, "completed"))

    def test_new_reference_is_rejected_while_purge_is_pending(self):
        artifact = self.register(b"reference race")

        with patch.object(
            self.storage, "delete_verified",
            side_effect=RuntimeError("pause after durable deletion intent"),
        ):
            result = self.worker.run_once(now=self.now, max_objects=1)
        self.assertEqual(result.purged, 0)
        self.assertEqual(self.state(artifact), (ArtifactObjectState.PURGE_PENDING, "deleting"))

        with self.database.transaction() as unit:
            with self.assertRaises(Exception):
                unit.artifacts.create_reference(
                    unit.connection,
                    artifact,
                    owner_type="event",
                    owner_id="event-during-purge",
                    scope=self.scope,
                    created_at=self.now,
                )

        retried = self.worker.run_once(now=self.now + timedelta(minutes=1))
        self.assertEqual(retried.purged, 1)

    def test_worker_batch_is_bounded(self):
        first = self.register(b"first")
        second = self.register(b"second")
        result = self.worker.run_once(now=self.now, max_objects=1)
        self.assertEqual(result.newly_claimed, 1)
        self.assertEqual(result.purged, 1)
        states = {first.sha256: self.state(first)[0], second.sha256: self.state(second)[0]}
        self.assertEqual(sum(state is ArtifactObjectState.PURGED for state in states.values()), 1)
        self.assertEqual(sum(state is ArtifactObjectState.AVAILABLE for state in states.values()), 1)

    def test_pending_object_without_durable_job_is_reported_not_deleted(self):
        artifact = self.register(b"orphan pending state")
        with self.database.transaction() as unit:
            unit.connection.execute(
                "UPDATE artifact_objects SET state = 'purge_pending' WHERE sha256 = ?",
                (artifact.sha256,),
            )
        result = self.worker.run_once(now=self.now)
        self.assertEqual(result.pending_without_job, (artifact.sha256,))
        self.assertTrue(self.object_path(artifact).is_file())
        self.assertEqual(self.state(artifact), (ArtifactObjectState.PURGE_PENDING, None))

    def test_reuploaded_purged_digest_can_be_purged_again_with_new_job(self):
        artifact = self.register(b"same digest lifecycle")
        first = self.worker.run_once(now=self.now)
        self.assertEqual(first.purged, 1)

        self.storage.put(io.BytesIO(b"same digest lifecycle"))
        with self.database.transaction() as unit:
            unit.artifacts.register_object(
                unit.connection,
                artifact,
                media_type="application/octet-stream",
                retention_class="standard",
                created_at=self.now,
            )
        second = self.worker.run_once(now=self.now + timedelta(days=1))
        self.assertEqual(second.purged, 1)
        with self.database.transaction() as unit:
            jobs = unit.connection.execute(
                "SELECT state FROM artifact_purge_jobs WHERE sha256 = ? ORDER BY created_at",
                (artifact.sha256,),
            ).fetchall()
        self.assertEqual([row["state"] for row in jobs], ["completed", "completed"])


    def test_restore_maintenance_lock_blocks_purge_until_owner_releases(self):
        artifact = self.register(b"restore gate")
        lock = ArtifactMaintenanceLock(self.maintenance_database)
        owner = lock.acquire(catalog_database=self.database, now=self.now)

        with self.assertRaises(ArtifactMaintenanceError):
            self.worker.run_once(now=self.now)
        self.assertTrue(self.object_path(artifact).is_file())
        self.assertEqual(self.state(artifact), (ArtifactObjectState.AVAILABLE, None))

        lock.release(owner)
        result = self.worker.run_once(now=self.now)
        self.assertEqual(result.purged, 1)

    def test_restore_lock_refuses_while_physical_purge_is_in_progress(self):
        artifact = self.register(b"purge wins serialization")
        with patch.object(
            self.storage, "delete_verified",
            side_effect=RuntimeError("pause after durable deletion intent"),
        ):
            self.worker.run_once(now=self.now, max_objects=1)

        lock = ArtifactMaintenanceLock(self.maintenance_database)
        with self.assertRaisesRegex(ArtifactMaintenanceError, "physical purge is in progress"):
            lock.acquire(catalog_database=self.database, now=self.now + timedelta(seconds=1))
        self.assertEqual(self.state(artifact), (ArtifactObjectState.PURGE_PENDING, "deleting"))

        result = self.worker.run_once(now=self.now + timedelta(minutes=1))
        self.assertEqual(result.purged, 1)
        owner = lock.acquire(catalog_database=self.database, now=self.now + timedelta(minutes=2))
        lock.release(owner)

    def test_maintenance_lock_is_owner_bound_and_stale_lock_fails_closed(self):
        lock = ArtifactMaintenanceLock(self.maintenance_database)
        owner = lock.acquire(catalog_database=self.database, now=self.now)
        with self.assertRaisesRegex(ArtifactMaintenanceError, "not held by this owner"):
            lock.release("another-owner")
        with self.assertRaises(ArtifactMaintenanceError):
            lock.release_stale(owner, operator_confirmed_quiescent=False)

        # A new process observes the durable lock; it is never auto-expired.
        replacement = ArtifactMaintenanceLock(self.maintenance_database)
        with self.assertRaises(ArtifactMaintenanceError):
            replacement.acquire(catalog_database=self.database, now=self.now + timedelta(days=365))
        replacement.release_stale(owner, operator_confirmed_quiescent=True)
        next_owner = lock.acquire(catalog_database=self.database, now=self.now + timedelta(days=366))
        lock.release(next_owner)

    def test_control_lock_survives_catalog_database_replacement(self):
        lock = ArtifactMaintenanceLock(self.maintenance_database)
        owner = lock.acquire(catalog_database=self.database, now=self.now)
        catalog_path = self.database.path
        for suffix in ("", "-wal", "-shm"):
            Path(f"{catalog_path}{suffix}").unlink(missing_ok=True)
        replacement_catalog = SQLiteDatabase(catalog_path)
        replacement_catalog.initialize()
        replacement_lock = ArtifactMaintenanceLock(self.maintenance_database)
        replacement_lock.assert_owner(owner)
        replacement_lock.release(owner)

    def test_invalid_batch_and_naive_clock_are_rejected(self):
        with self.assertRaises(ValueError):
            self.worker.run_once(now=self.now, max_objects=0)
        with self.assertRaisesRegex(ValueError, "timezone-aware"):
            self.worker.run_once(now=datetime(2027, 1, 10))


if __name__ == "__main__":
    unittest.main()
