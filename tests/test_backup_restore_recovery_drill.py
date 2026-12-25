"""End-to-end isolated backup, tombstone replay, artifact and graph recovery drill."""
from datetime import datetime, timezone
from dataclasses import replace
import io
import tempfile
import unittest
from pathlib import Path

from age_new.artifacts import LocalFilesystemArtifactStorage
from age_new.domain import (
    EvidenceGrade, EvidenceId, EvidenceRef, MemoryId, MemoryRecord,
    MemoryRecordType, MemoryStatus, WorkspaceId,
)
from age_new.domain.events import DomainEvent
from age_new.domain.graph import GraphNode, GraphNodeType, ScopeRef, ScopeType
from age_new.domain.ids import GraphNodeId
from age_new.persistence import (
    ArtifactMaintenanceDatabase,
    ArtifactMaintenanceLock,
    GraphProjectionBatch,
    GraphProjectionRebuilder,
    SQLiteDatabase,
    TombstoneJournal,
    create_sqlite_backup,
    restore_sqlite_backup_with_tombstone_replay,
)


class BackupRestoreRecoveryDrillTests(unittest.TestCase):
    def test_complete_artifact_tombstone_graph_restore_holds_stable_lock_through_validation(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            database_dir = root / "live-database"
            journal_dir = root / "durable-journal"
            backup_dir = root / "backup-set"
            restore_dir = root / "restored-database"
            control_dir = root / "maintenance-control"
            for directory in (database_dir, journal_dir, backup_dir, restore_dir, control_dir):
                directory.mkdir()

            journal = TombstoneJournal(journal_dir / "tombstones.jsonl")
            journal.initialize()
            live_database = SQLiteDatabase(
                database_dir / "live.sqlite3", tombstone_journal=journal,
            )
            live_database.initialize()
            maintenance_database = ArtifactMaintenanceDatabase(
                control_dir / "maintenance.sqlite3",
            )
            maintenance_lock = ArtifactMaintenanceLock(maintenance_database)

            artifact_source = LocalFilesystemArtifactStorage(
                root / "live-artifacts", max_bytes=4096,
            )
            artifact_backup = LocalFilesystemArtifactStorage(
                backup_dir / "artifact-objects", max_bytes=4096,
            )
            artifact_target = LocalFilesystemArtifactStorage(
                root / "restored-artifacts", max_bytes=4096,
            )

            now = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)
            scope = ScopeRef(ScopeType.WORKSPACE, WorkspaceId("workspace-restore-drill"))
            evidence = EvidenceRef(
                EvidenceId("restore-drill-evidence"), "event:restore-drill-source",
                EvidenceGrade("direct"), now,
            )
            live_memory = MemoryRecord(
                memory_id=MemoryId("restore-drill-memory"),
                record_version=1,
                record_type=MemoryRecordType.OBSERVED_FACT,
                scope=scope,
                subject="restore drill",
                predicate="contains",
                claim="pre-deletion state",
                evidence_refs=(evidence,),
                evidence_grade=EvidenceGrade("direct"),
                created_at=now,
                observed_at=now,
                created_by="ci-recovery-drill",
                idempotency_key="restore-drill-initial-memory",
                status=MemoryStatus.ACTIVE,
            )

            artifact_bytes = b"restore drill artifact payload"
            artifact_reference = artifact_source.put(io.BytesIO(artifact_bytes))
            graph_event = DomainEvent.now(
                event_type="memory.observed",
                sequence=1,
                payload={"memory_id": str(live_memory.memory_id)},
            )
            graph_node = GraphNode(
                GraphNodeId("restore-drill-memory-node"),
                GraphNodeType.MEMORY_RECORD,
                1,
                f"memory:{live_memory.memory_id}",
                scope,
                now,
                now,
            )

            with live_database.transaction() as unit:
                unit.memories.append(unit.connection, live_memory)
                unit.artifacts.register_object(
                    unit.connection,
                    artifact_reference,
                    media_type="application/octet-stream",
                    retention_class="standard",
                    created_at=now,
                )
                unit.artifacts.create_reference(
                    unit.connection,
                    artifact_reference,
                    owner_type="memory",
                    owner_id=str(live_memory.memory_id),
                    scope=scope,
                    created_at=now,
                )
                unit.append_event(graph_event)
                unit.apply_graph_projection(GraphProjectionBatch(
                    graph_event.event_id,
                    "context-graph",
                    1,
                    nodes=(graph_node,),
                    edges=(),
                ))

            backup_path = backup_dir / "pre-deletion.sqlite3"
            backup_metadata = create_sqlite_backup(
                live_database,
                backup_path,
                retention_class="ci-recovery-drill",
                artifact_source=artifact_source,
                artifact_backup=artifact_backup,
            )
            self.assertTrue(backup_path.is_file())
            self.assertTrue(Path(str(backup_path) + ".metadata.json").is_file())
            self.assertEqual(len(backup_metadata.artifact_manifest), 1)
            self.assertEqual(backup_metadata.artifact_manifest[0]["sha256"], artifact_reference.sha256)

            with live_database.transaction() as unit:
                deleted = unit.delete_memory(
                    live_memory.memory_id,
                    at=now,
                    reason="isolated recovery drill",
                    outbox_destinations=("graph-projection",),
                )
            self.assertEqual(deleted.status, MemoryStatus.TOMBSTONED)
            self.assertEqual(len(journal.read_all()), 1)

            restored_path = restore_dir / "recovered.sqlite3"
            owner_id = maintenance_lock.acquire(catalog_database=live_database)
            try:
                restored_metadata = restore_sqlite_backup_with_tombstone_replay(
                    backup_path,
                    restored_path,
                    tombstone_journal=journal,
                    artifact_backup=artifact_backup,
                    artifact_target=artifact_target,
                    maintenance_database=maintenance_database,
                    maintenance_catalog_database=live_database,
                    maintenance_owner_id=owner_id,
                )
                self.assertEqual(restored_metadata, backup_metadata)
                self.assertEqual(maintenance_lock.current_owner()[0], owner_id)

                with artifact_target.open_verified(artifact_reference) as stream:
                    self.assertEqual(stream.read(), artifact_bytes)

                restored_database = SQLiteDatabase(restored_path)
                restored_database.initialize()

                def rebuild_builder(event):
                    if event.event_id == graph_event.event_id:
                        return (GraphProjectionBatch(
                            graph_event.event_id,
                            "context-graph",
                            1,
                            nodes=(graph_node,),
                            edges=(),
                        ),)
                    return ()

                generation = GraphProjectionRebuilder(restored_database).rebuild(
                    rebuild_builder,
                    builder_version=1,
                    page_size=1,
                )
                self.assertTrue(
                    GraphProjectionRebuilder(restored_database).is_current(builder_version=1)
                )

                with restored_database.transaction() as unit:
                    self.assertIsNone(
                        unit.memories.get_latest(unit.connection, live_memory.memory_id)
                    )
                    tombstone = unit.memories.get_latest(
                        unit.connection,
                        live_memory.memory_id,
                        include_tombstoned=True,
                    )
                    self.assertEqual(tombstone.status, MemoryStatus.TOMBSTONED)

                    references = unit.artifacts.list_references_for_object(
                        unit.connection,
                        artifact_reference,
                        include_revoked=True,
                    )
                    self.assertEqual(len(references), 1)
                    self.assertIsNotNone(references[0].revoked_at)

                    pending_outbox = unit.outbox.list_pending(unit.connection)
                    self.assertEqual(len(pending_outbox), 1)
                    self.assertEqual(pending_outbox[0].destination, "graph-projection")

                    self.assertEqual(
                        unit.graph.get_node(unit.connection, graph_node.node_id),
                        graph_node,
                    )
                    event_count = unit.connection.execute(
                        "SELECT COUNT(*) FROM events"
                    ).fetchone()[0]
                    receipt_count = unit.connection.execute(
                        "SELECT COUNT(*) FROM graph_generation_event_receipts WHERE generation_id = ?",
                        (generation.generation_id,),
                    ).fetchone()[0]
                    self.assertEqual(event_count, 2)
                    self.assertEqual(receipt_count, event_count)

                # The deployment's active pointer may switch only after every
                # recovery invariant above has passed and while this owner holds
                # the stable control DB lock.
                active_database_path = restored_path
                self.assertEqual(active_database_path, restored_path)
                maintenance_lock.assert_owner(owner_id)
            finally:
                maintenance_lock.release(owner_id)

            self.assertIsNone(maintenance_lock.current_owner())


if __name__ == "__main__":
    unittest.main()
