from hashlib import sha256
import io
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

from age_new.artifacts import ArtifactRef, LocalFilesystemArtifactStorage
from age_new.domain import (
    EvidenceGrade, EvidenceId, EvidenceRef, EventId, MemoryId, MemoryRecord,
    MemoryRecordType, MemoryStatus, WorkspaceId,
)
from age_new.domain.events import DomainEvent
from age_new.domain.graph import GraphNode, GraphNodeType, ScopeRef, ScopeType
from age_new.domain.ids import GraphNodeId
from age_new.persistence import (
    ArtifactMaintenanceDatabase, GraphProjectionBatch, GraphProjectionRebuilder, SQLiteDatabase,
    create_sqlite_backup, replay_tombstone_journal,
    restore_sqlite_backup_with_tombstone_replay,
)
from age_new.persistence.tombstone_journal import (
    TombstoneJournal, TombstoneJournalError,
)


class TombstoneJournalTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.path = Path(self.temp_dir.name) / "state" / "tombstones.jsonl"
        self.path.parent.mkdir()
        self.now = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)
        evidence = EvidenceRef(
            EvidenceId("evidence-1"), "event:source-1",
            EvidenceGrade("direct"), self.now,
        )
        self.record = MemoryRecord(
            memory_id=MemoryId("memory-1"), record_version=2,
            record_type=MemoryRecordType.OBSERVED_FACT,
            scope=ScopeRef(ScopeType.WORKSPACE, WorkspaceId("workspace-1")),
            subject="subject", predicate="predicate", claim="tombstone",
            evidence_refs=(evidence,), evidence_grade=EvidenceGrade("direct"),
            created_at=self.now, observed_at=self.now, created_by="test",
            idempotency_key="delete-memory-1", status=MemoryStatus.TOMBSTONED,
        )
        self.event = DomainEvent.now(
            event_type="memory.tombstoned", sequence=1,
            payload={
                "memory_id": str(self.record.memory_id),
                "record_version": self.record.record_version,
            },
        )
        self.journal = TombstoneJournal(self.path)
        self.journal.initialize()

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_first_append_and_full_record_round_trip(self):
        entry = self.journal.append(self.record, self.event)
        self.assertEqual(entry.sequence, 1)
        restored = self.journal.read_all()
        self.assertEqual(len(restored), 1)
        self.assertEqual(restored[0].tombstone, self.record)
        self.assertEqual(restored[0].event, self.event)

    def test_append_is_idempotent_for_identical_event(self):
        first = self.journal.append(self.record, self.event)
        second = self.journal.append(self.record, self.event)
        self.assertEqual(first, second)
        self.assertEqual(len(self.journal.read_all()), 1)

    def test_event_id_reuse_with_different_payload_is_rejected(self):
        self.journal.append(self.record, self.event)
        changed = replace(self.record, claim="different tombstone")
        with self.assertRaises(TombstoneJournalError):
            self.journal.append(changed, self.event)

    def test_tampered_or_truncated_journal_fails_closed(self):
        self.journal.append(self.record, self.event)
        original = self.path.read_bytes()
        self.path.write_bytes(original.replace(b"tombstone", b"tampered", 1))
        with self.assertRaises(TombstoneJournalError):
            self.journal.read_all()
        self.path.write_bytes(original[:-1])
        with self.assertRaises(TombstoneJournalError):
            self.journal.read_all()

    def test_clean_tail_truncation_is_detected_by_external_head_anchor(self):
        self.journal.append(self.record, self.event)
        second_record = replace(
            self.record, memory_id=MemoryId("memory-2"), record_version=1,
            idempotency_key="delete-memory-2",
        )
        second_event = DomainEvent.now(
            event_type="memory.tombstoned", sequence=1,
            payload={"memory_id": str(second_record.memory_id), "record_version": 1},
        )
        self.journal.append(second_record, second_event)
        lines = self.path.read_bytes().splitlines(keepends=True)
        self.assertEqual(len(lines), 3)
        self.path.write_bytes(b"".join(lines[:2]))
        with self.assertRaises(TombstoneJournalError):
            self.journal.read_all()

    def test_missing_or_tampered_head_anchor_fails_closed(self):
        self.journal.append(self.record, self.event)
        self.journal.head_path.unlink()
        with self.assertRaises(TombstoneJournalError):
            self.journal.read_all()

    def test_missing_and_empty_journal_fail_closed_on_read(self):
        self.path.unlink()
        with self.assertRaises(TombstoneJournalError):
            self.journal.read_all()
        self.path.touch()
        with self.assertRaises(TombstoneJournalError):
            self.journal.read_all()

    def test_replay_restores_full_tombstone_event_and_outbox_idempotently(self):
        database = SQLiteDatabase(Path(self.temp_dir.name) / "restored" / "state.sqlite3")
        database.path.parent.mkdir()
        database.initialize()
        self.journal.append(
            self.record, self.event, outbox_destinations=("graph-projection",),
        )

        self.assertEqual(replay_tombstone_journal(database, self.journal), 1)
        self.assertEqual(replay_tombstone_journal(database, self.journal), 1)
        with database.transaction() as uow:
            self.assertIsNone(uow.memories.get_latest(uow.connection, self.record.memory_id))
            self.assertEqual(
                uow.memories.get_latest(
                    uow.connection, self.record.memory_id, include_tombstoned=True,
                ),
                self.record,
            )
            self.assertEqual(uow.events.get(uow.connection, self.event.event_id), self.event)
            pending = uow.outbox.list_pending(uow.connection)
            self.assertEqual(len(pending), 1)
            self.assertEqual(pending[0].destination, "graph-projection")

    def test_delete_memory_journals_before_database_commit(self):
        database_dir = Path(self.temp_dir.name) / "database"
        journal_dir = Path(self.temp_dir.name) / "journal"
        database_dir.mkdir()
        journal_dir.mkdir()
        journal = TombstoneJournal(journal_dir / "tombstones.jsonl")
        journal.initialize()
        database = SQLiteDatabase(
            database_dir / "state.sqlite3", tombstone_journal=journal,
        )
        database.initialize()
        live_record = replace(
            self.record, record_version=1, status=MemoryStatus.ACTIVE,
            claim="live", idempotency_key="initial-memory",
        )
        artifact_bytes = b"memory evidence artifact"
        artifact_ref = ArtifactRef(sha256(artifact_bytes).hexdigest(), len(artifact_bytes))
        with database.transaction() as uow:
            uow.memories.append(uow.connection, live_record)
            uow.artifacts.register_object(
                uow.connection, artifact_ref,
                media_type="application/octet-stream", retention_class="test",
                created_at=self.now,
            )
            uow.artifacts.create_reference(
                uow.connection, artifact_ref,
                owner_type="memory", owner_id=str(live_record.memory_id),
                scope=live_record.scope, created_at=self.now,
            )
        with self.assertRaisesRegex(RuntimeError, "abort after journal"):
            with database.transaction() as uow:
                deleted = uow.delete_memory(
                    self.record.memory_id, at=self.now, reason="user request",
                    outbox_destinations=("graph-projection",),
                )
                self.assertEqual(deleted.status, MemoryStatus.TOMBSTONED)
                raise RuntimeError("abort after journal")
        self.assertEqual(len(journal.read_all()), 1)
        with self.assertRaisesRegex(RuntimeError, "database.initialize"):
            with database.transaction():
                pass
        database.initialize()
        with database.transaction() as uow:
            self.assertIsNone(uow.memories.get_latest(uow.connection, self.record.memory_id))
            self.assertEqual(
                uow.memories.get_latest(
                    uow.connection, self.record.memory_id, include_tombstoned=True,
                ).status,
                MemoryStatus.TOMBSTONED,
            )
            refs = uow.artifacts.list_references_for_object(
                uow.connection, artifact_ref, include_revoked=True,
            )
            self.assertEqual(len(refs), 1)
            self.assertEqual(refs[0].revoked_at, self.now)

    def test_restore_publishes_only_after_deletion_replay(self):
        database_dir = Path(self.temp_dir.name) / "live-db"
        journal_dir = Path(self.temp_dir.name) / "durable-journal"
        backup_dir = Path(self.temp_dir.name) / "backups"
        restore_dir = Path(self.temp_dir.name) / "restored"
        for directory in (database_dir, journal_dir, backup_dir, restore_dir):
            directory.mkdir()
        journal = TombstoneJournal(journal_dir / "tombstones.jsonl")
        journal.initialize()
        database = SQLiteDatabase(
            database_dir / "live.sqlite3", tombstone_journal=journal,
        )
        database.initialize()
        live_record = replace(
            self.record, record_version=1, status=MemoryStatus.ACTIVE,
            claim="live", idempotency_key="pre-backup-memory",
        )
        artifact_bytes = b"backup memory evidence artifact"
        artifact_ref = ArtifactRef(sha256(artifact_bytes).hexdigest(), len(artifact_bytes))
        artifact_source = LocalFilesystemArtifactStorage(
            backup_dir / "source-artifacts", max_bytes=4096,
        )
        artifact_backup = LocalFilesystemArtifactStorage(
            backup_dir / "backup-artifacts", max_bytes=4096,
        )
        artifact_target = LocalFilesystemArtifactStorage(
            restore_dir / "restored-artifacts", max_bytes=4096,
        )
        self.assertEqual(artifact_source.put(io.BytesIO(artifact_bytes)), artifact_ref)
        with database.transaction() as uow:
            uow.memories.append(uow.connection, live_record)
            uow.artifacts.register_object(
                uow.connection, artifact_ref,
                media_type="application/octet-stream", retention_class="test",
                created_at=self.now,
            )
            uow.artifacts.create_reference(
                uow.connection, artifact_ref,
                owner_type="memory", owner_id=str(live_record.memory_id),
                scope=live_record.scope, created_at=self.now,
            )
        backup = backup_dir / "before-delete.sqlite3"
        create_sqlite_backup(
            database, backup, retention_class="test",
            artifact_source=artifact_source, artifact_backup=artifact_backup,
        )
        with database.transaction() as uow:
            uow.delete_memory(
                live_record.memory_id, at=self.now, reason="user request",
                outbox_destinations=("graph-projection",),
            )

        restored_path = restore_dir / "recovered.sqlite3"
        restore_sqlite_backup_with_tombstone_replay(
            backup, restored_path, tombstone_journal=journal,
            artifact_backup=artifact_backup, artifact_target=artifact_target,
            maintenance_database=ArtifactMaintenanceDatabase(backup_dir / 'maintenance-control.sqlite3'),
            maintenance_catalog_database=database,
        )
        with artifact_target.open_verified(artifact_ref) as stream:
            self.assertEqual(stream.read(), artifact_bytes)
        restored = SQLiteDatabase(restored_path)
        restored.initialize()
        with restored.transaction() as uow:
            self.assertIsNone(uow.memories.get_latest(uow.connection, live_record.memory_id))
            tombstone = uow.memories.get_latest(
                uow.connection, live_record.memory_id, include_tombstoned=True,
            )
            self.assertEqual(tombstone.status, MemoryStatus.TOMBSTONED)
            self.assertEqual(len(uow.outbox.list_pending(uow.connection)), 1)
            refs = uow.artifacts.list_references_for_object(
                uow.connection, artifact_ref, include_revoked=True,
            )
            self.assertEqual(len(refs), 1)
            self.assertEqual(refs[0].revoked_at, self.now)

    def test_restore_rebuilds_graph_from_event_store_after_tombstone_replay(self):
        database_dir = Path(self.temp_dir.name) / "graph-live-db"
        journal_dir = Path(self.temp_dir.name) / "graph-durable-journal"
        backup_dir = Path(self.temp_dir.name) / "graph-backups"
        restore_dir = Path(self.temp_dir.name) / "graph-restored"
        for directory in (database_dir, journal_dir, backup_dir, restore_dir):
            directory.mkdir()
        journal = TombstoneJournal(journal_dir / "tombstones.jsonl")
        journal.initialize()
        database = SQLiteDatabase(
            database_dir / "live.sqlite3", tombstone_journal=journal,
        )
        database.initialize()
        live_record = replace(
            self.record, record_version=1, status=MemoryStatus.ACTIVE,
            claim="live", idempotency_key="graph-pre-backup-memory",
        )
        graph_event = DomainEvent.now(
            event_type="memory.observed", sequence=1,
            payload={"memory_id": str(live_record.memory_id)},
        )
        graph_node = GraphNode(
            GraphNodeId("restored-memory-node"), GraphNodeType.MEMORY_RECORD, 1,
            f"memory:{live_record.memory_id}", live_record.scope,
            self.now, self.now,
        )
        with database.transaction() as uow:
            uow.memories.append(uow.connection, live_record)
            uow.append_event(graph_event)
            uow.apply_graph_projection(GraphProjectionBatch(
                graph_event.event_id, "context-graph", 1,
                nodes=(graph_node,), edges=(),
            ))
        backup = backup_dir / "before-delete.sqlite3"
        create_sqlite_backup(database, backup, retention_class="test")
        with database.transaction() as uow:
            uow.delete_memory(
                live_record.memory_id, at=self.now, reason="user request",
                outbox_destinations=("graph-projection",),
            )

        restored_path = restore_dir / "recovered.sqlite3"
        restore_sqlite_backup_with_tombstone_replay(
            backup, restored_path, tombstone_journal=journal,
        )
        restored = SQLiteDatabase(restored_path)
        restored.initialize()

        def rebuild_builder(event):
            if event.event_id == graph_event.event_id:
                return (GraphProjectionBatch(
                    event.event_id, "context-graph", 1,
                    nodes=(graph_node,), edges=(),
                ),)
            return ()

        rebuilt = GraphProjectionRebuilder(restored).rebuild(
            rebuild_builder, builder_version=1, page_size=1,
        )
        with restored.transaction() as uow:
            self.assertEqual(
                uow.graph.get_node(uow.connection, graph_node.node_id),
                graph_node,
            )
            self.assertEqual(
                uow.connection.execute(
                    "SELECT COUNT(*) FROM events"
                ).fetchone()[0],
                2,
            )
            self.assertEqual(
                uow.connection.execute(
                    "SELECT COUNT(*) FROM graph_generation_event_receipts "
                    "WHERE generation_id = ?",
                    (rebuilt.generation_id,),
                ).fetchone()[0],
                2,
            )
            self.assertEqual(
                uow.connection.execute(
                    "SELECT source_event_count FROM graph_projection_generations "
                    "WHERE generation_id = ?",
                    (rebuilt.generation_id,),
                ).fetchone()[0],
                2,
            )
            tombstone = uow.memories.get_latest(
                uow.connection, live_record.memory_id, include_tombstoned=True,
            )
            self.assertEqual(tombstone.status, MemoryStatus.TOMBSTONED)
            self.assertEqual(len(uow.outbox.list_pending(uow.connection)), 1)

    def test_replay_restore_syncs_directory_and_rolls_back_on_sync_failure(self):
        from unittest.mock import patch
        import age_new.persistence.backup as backup_module

        database_dir = Path(self.temp_dir.name) / "sync-live-db"
        journal_dir = Path(self.temp_dir.name) / "sync-durable-journal"
        backup_dir = Path(self.temp_dir.name) / "sync-backups"
        restore_dir = Path(self.temp_dir.name) / "sync-restored"
        for directory in (database_dir, journal_dir, backup_dir, restore_dir):
            directory.mkdir()
        journal = TombstoneJournal(journal_dir / "tombstones.jsonl")
        journal.initialize()
        database = SQLiteDatabase(database_dir / "live.sqlite3", tombstone_journal=journal)
        database.initialize()
        backup_path = backup_dir / "snapshot.sqlite3"
        create_sqlite_backup(database, backup_path, retention_class="test")

        real_sync = backup_module._fsync_directory
        calls = 0
        def fail_final_publication_once(directory):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError("simulated directory fsync failure")
            return real_sync(directory)

        destination = restore_dir / "must-not-publish.sqlite3"
        with patch.object(backup_module, "_fsync_directory", side_effect=fail_final_publication_once):
            with self.assertRaisesRegex(OSError, "simulated directory fsync failure"):
                restore_sqlite_backup_with_tombstone_replay(
                    backup_path, destination, tombstone_journal=journal,
                )

        self.assertEqual(calls, 3)
        self.assertFalse(destination.exists())
        self.assertEqual(tuple(restore_dir.iterdir()), ())

    def test_restore_does_not_publish_when_journal_verification_fails(self):
        database_dir = Path(self.temp_dir.name) / "failed-live-db"
        journal_dir = Path(self.temp_dir.name) / "failed-durable-journal"
        backup_dir = Path(self.temp_dir.name) / "failed-backups"
        restore_dir = Path(self.temp_dir.name) / "failed-restored"
        for directory in (database_dir, journal_dir, backup_dir, restore_dir):
            directory.mkdir()
        journal = TombstoneJournal(journal_dir / "tombstones.jsonl")
        journal.initialize()
        database = SQLiteDatabase(
            database_dir / "live.sqlite3", tombstone_journal=journal,
        )
        database.initialize()
        live_record = replace(
            self.record, record_version=1, status=MemoryStatus.ACTIVE,
            claim="live", idempotency_key="pre-backup-memory-failed-restore",
        )
        with database.transaction() as uow:
            uow.memories.append(uow.connection, live_record)
        backup = backup_dir / "before-delete.sqlite3"
        create_sqlite_backup(database, backup, retention_class="test")
        with database.transaction() as uow:
            uow.delete_memory(
                live_record.memory_id, at=self.now, reason="user request",
                outbox_destinations=("graph-projection",),
            )

        journal_bytes = journal.path.read_bytes()
        self.assertIn(b"memory.tombstoned", journal_bytes)
        journal.path.write_bytes(journal_bytes.replace(
            b"memory.tombstoned", b"memory.tampered",
        ))
        restored_path = restore_dir / "must-not-publish.sqlite3"
        with self.assertRaises(TombstoneJournalError):
            restore_sqlite_backup_with_tombstone_replay(
                backup, restored_path, tombstone_journal=journal,
            )
        self.assertFalse(restored_path.exists())
        self.assertEqual(tuple(restore_dir.iterdir()), ())

    def test_journal_requires_absolute_path_and_matching_event(self):
        with self.assertRaises(ValueError):
            TombstoneJournal("relative.jsonl")
        bad_event = DomainEvent.now(
            event_type="memory.tombstoned", sequence=1,
            payload={"memory_id": "other", "record_version": 2},
        )
        with self.assertRaises(ValueError):
            self.journal.append(self.record, bad_event)


if __name__ == "__main__":
    unittest.main()
