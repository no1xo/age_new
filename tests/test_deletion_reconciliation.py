"""Cross-component deletion, access revocation, backup retention and purge regression."""
import io
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from age_new.artifacts import LocalFilesystemArtifactStorage
from age_new.domain import (
    EvidenceGrade, EvidenceId, EvidenceRef, MemoryId, MemoryRecord,
    MemoryRecordType, MemoryStatus, WorkspaceId,
)
from age_new.domain.graph import ScopeRef, ScopeType
from age_new.persistence import (
    ArtifactBackupPinStore,
    ArtifactCatalog,
    ArtifactMaintenanceDatabase,
    ArtifactPurgeWorker,
    ArtifactReadService,
    ArtifactAccessDenied,
    OutboxDispatcher,
    SQLiteDatabase,
    TombstoneJournal,
    create_sqlite_backup,
)


class DeletionReconciliationTests(unittest.TestCase):
    def test_tombstone_revokes_reads_but_retained_backup_pin_blocks_live_purge(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for name in ("database", "journal", "backup", "maintenance"):
                (root / name).mkdir()

            deleted_at = datetime(2026, 12, 2, tzinfo=timezone.utc)
            purge_at = datetime(2027, 1, 10, tzinfo=timezone.utc)
            scope = ScopeRef(ScopeType.WORKSPACE, WorkspaceId("workspace-delete-reconcile"))
            memory_id = MemoryId("memory-delete-reconcile")
            evidence = EvidenceRef(
                EvidenceId("evidence-delete-reconcile"),
                "event:delete-reconcile-source",
                EvidenceGrade("direct"),
                deleted_at,
            )
            memory = MemoryRecord(
                memory_id=memory_id,
                record_version=1,
                record_type=MemoryRecordType.OBSERVED_FACT,
                scope=scope,
                subject="deletion reconciliation",
                predicate="references",
                claim="synthetic test artifact",
                evidence_refs=(evidence,),
                evidence_grade=EvidenceGrade("direct"),
                created_at=deleted_at - timedelta(days=1),
                observed_at=deleted_at - timedelta(days=1),
                created_by="ci-deletion-reconciliation",
                idempotency_key="delete-reconcile-memory-v1",
                status=MemoryStatus.ACTIVE,
            )

            journal = TombstoneJournal(root / "journal" / "tombstones.jsonl")
            journal.initialize()
            database = SQLiteDatabase(
                root / "database" / "active.sqlite3",
                tombstone_journal=journal,
            )
            database.initialize()
            maintenance_database = ArtifactMaintenanceDatabase(
                root / "maintenance" / "control.sqlite3",
            )
            live_store = LocalFilesystemArtifactStorage(
                root / "live-artifacts", max_bytes=4096,
            )
            backup_store = LocalFilesystemArtifactStorage(
                root / "backup-artifacts", max_bytes=4096,
            )
            payload = b"synthetic evidence bytes retained by backup"
            artifact = live_store.put(io.BytesIO(payload))
            with database.transaction() as unit:
                unit.memories.append(unit.connection, memory)
                unit.artifacts.register_object(
                    unit.connection,
                    artifact,
                    media_type="application/octet-stream",
                    retention_class="short-lived",
                    created_at=memory.created_at,
                )
                artifact_reference = unit.artifacts.create_reference(
                    unit.connection,
                    artifact,
                    owner_type="memory",
                    owner_id=str(memory_id),
                    scope=scope,
                    created_at=memory.created_at,
                )

            reader = ArtifactReadService(ArtifactCatalog(), live_store)
            with database.transaction() as unit:
                with reader.open_verified(
                    unit.connection,
                    artifact_reference.reference_id,
                    principal_scope=scope,
                ) as stream:
                    self.assertEqual(stream.read(), payload)

            backup_path = root / "backup" / "pre-deletion.sqlite3"
            metadata = create_sqlite_backup(
                database,
                backup_path,
                retention_class="ci-deletion-reconciliation",
                artifact_source=live_store,
                artifact_backup=backup_store,
            )
            self.assertTrue(Path(str(backup_path) + ".metadata.json").is_file())
            with database.transaction() as unit:
                pin_set = ArtifactBackupPinStore().get_snapshot(
                    unit.connection, metadata.snapshot_id,
                )
            self.assertEqual(pin_set.state, "complete")
            self.assertEqual(pin_set.sha256s, (artifact.sha256,))

            with database.transaction() as unit:
                tombstone = unit.delete_memory(
                    memory_id,
                    at=deleted_at,
                    reason="synthetic deletion reconciliation test",
                    outbox_destinations=("graph-projection",),
                )
                self.assertEqual(tombstone.status, MemoryStatus.TOMBSTONED)

            with database.transaction() as unit:
                self.assertIsNone(unit.memories.get_latest(unit.connection, memory_id))
                refs = unit.artifacts.list_references_for_object(
                    unit.connection, artifact, include_revoked=True,
                )
                self.assertEqual(len(refs), 1)
                self.assertEqual(refs[0].revoked_at, deleted_at)
                pending = unit.outbox.list_pending(unit.connection)
                self.assertEqual(len(pending), 1)
                self.assertEqual(pending[0].destination, "graph-projection")
                event = unit.events.get(unit.connection, pending[0].event_id)
                self.assertEqual(event.event_type, "memory.tombstoned")

            # Verify the durable outbox record is handed to the configured
            # transport and acknowledged. This is transport acceptance only;
            # it does not claim that a downstream projection consumer ran.
            class RecordingTransport:
                def __init__(self):
                    self.deliveries = []

                def publish(self, destination, delivered_event):
                    self.deliveries.append((destination, delivered_event.event_id, delivered_event.event_type))

            transport = RecordingTransport()
            dispatch = OutboxDispatcher(
                database,
                transport,
                worker_id="ci-deletion-outbox-dispatch",
                clock=lambda: deleted_at + timedelta(seconds=1),
            )
            dispatch_result = dispatch.dispatch_once()
            self.assertEqual(
                (dispatch_result.claimed, dispatch_result.delivered, dispatch_result.deferred),
                (1, 1, 0),
            )
            self.assertEqual(
                transport.deliveries,
                [("graph-projection", event.event_id, "memory.tombstoned")],
            )
            with database.transaction() as unit:
                self.assertEqual(unit.outbox.list_pending(unit.connection), ())

            with database.transaction() as unit:
                with self.assertRaises(ArtifactAccessDenied):
                    with reader.open_verified(
                        unit.connection,
                        artifact_reference.reference_id,
                        principal_scope=scope,
                    ):
                        self.fail("revoked artifact bytes must never be yielded")

            worker = ArtifactPurgeWorker(
                database,
                live_store,
                retention_periods={"short-lived": timedelta(days=1)},
                maintenance_database=maintenance_database,
            )
            retained = worker.run_once(now=purge_at)
            self.assertEqual(retained.newly_claimed, 0)
            self.assertEqual(retained.purged, 0)
            self.assertTrue(live_store._object_path(
                artifact.sha256, create_directories=False,
            ).is_file())

            # Retire the SQLite backup restore point before releasing its pin.
            # The immutable backup object is deliberately left untouched: this
            # test does not claim physical erasure from backup media.
            backup_path.unlink()
            Path(str(backup_path) + ".metadata.json").unlink()
            with database.transaction() as unit:
                retired = ArtifactBackupPinStore().retire_snapshot(
                    unit.connection, metadata.snapshot_id,
                )
            self.assertEqual(retired.state, "retired")

            purged = worker.run_once(now=purge_at + timedelta(minutes=1))
            self.assertEqual(purged.newly_claimed, 1)
            self.assertEqual(purged.purged, 1)
            self.assertEqual(purged.failed, ())
            self.assertFalse(live_store._object_path(
                artifact.sha256, create_directories=False,
            ).exists())

            with database.transaction() as unit:
                obj = unit.artifacts.get_object(unit.connection, artifact.sha256)
                job = unit.connection.execute(
                    "SELECT state FROM artifact_purge_jobs WHERE sha256 = ?",
                    (artifact.sha256,),
                ).fetchone()
            self.assertEqual(obj.state.value, "purged")
            self.assertEqual(job["state"], "completed")

            # A retained backup copy remains outside the live-store purge scope.
            with backup_store.open_verified(artifact) as stream:
                self.assertEqual(stream.read(), payload)


if __name__ == "__main__":
    unittest.main()
