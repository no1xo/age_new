import sqlite3
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

from age_new.domain import (
    EvidenceGrade, EvidenceId, EvidenceRef, MemoryId, MemoryRecord,
    MemoryRecordType, MemoryStatus, MemoryVersionRef, WorkspaceId,
)
from age_new.domain.graph import ScopeRef, ScopeType
from age_new.persistence import MemoryIdempotencyConflict, MemoryRecordConflict, SQLiteDatabase


class MemoryRepositoryTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.database = SQLiteDatabase(Path(self.temp_dir.name) / "memory.sqlite3")
        self.database.initialize()
        self.now = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)
        self.scope = ScopeRef(ScopeType.WORKSPACE, WorkspaceId("workspace-1"))
        self.evidence = EvidenceRef(EvidenceId("evidence-1"), "event:source-1", EvidenceGrade("direct"), self.now)

    def tearDown(self):
        self.temp_dir.cleanup()

    def make_record(self, version=1, **overrides):
        values = {
            "memory_id": MemoryId("memory-1"), "record_version": version,
            "record_type": MemoryRecordType.OBSERVED_FACT, "scope": self.scope,
            "subject": "task:build", "predicate": "status", "claim": "passed",
            "evidence_refs": (self.evidence,), "evidence_grade": EvidenceGrade("direct"),
            "created_at": self.now, "observed_at": self.now,
            "created_by": "agent:reviewer", "idempotency_key": f"write-{version}",
        }
        values.update(overrides)
        return MemoryRecord(**values)

    def test_memory_record_round_trip_preserves_provenance_and_lineage(self):
        first = self.make_record()
        second = self.make_record(2, claim="passed after rerun", supersedes=MemoryVersionRef(first.memory_id, 1))
        with self.database.transaction() as uow:
            self.assertTrue(uow.memories.append(uow.connection, first))
            self.assertTrue(uow.memories.append(uow.connection, second))
        with self.database.transaction() as uow:
            self.assertEqual(uow.memories.get_record(uow.connection, first.memory_id, 1), first)
            self.assertEqual(uow.memories.get_latest(uow.connection, first.memory_id), second)

    def test_identical_write_replay_is_idempotent(self):
        record = self.make_record()
        with self.database.transaction() as uow:
            self.assertTrue(uow.memories.append(uow.connection, record))
        with self.database.transaction() as uow:
            self.assertFalse(uow.memories.append(uow.connection, record))

    def test_same_version_with_changed_content_is_rejected(self):
        record = self.make_record()
        with self.database.transaction() as uow:
            uow.memories.append(uow.connection, record)
        with self.assertRaises(MemoryRecordConflict):
            with self.database.transaction() as uow:
                uow.memories.append(uow.connection, replace(record, claim="tampered"))

    def test_idempotency_key_cannot_be_reused_for_different_write(self):
        record = self.make_record()
        other = self.make_record(2, memory_id=MemoryId("memory-2"), idempotency_key=record.idempotency_key)
        with self.database.transaction() as uow:
            uow.memories.append(uow.connection, record)
        with self.assertRaises(MemoryIdempotencyConflict):
            with self.database.transaction() as uow:
                uow.memories.append(uow.connection, other)

    def test_versions_must_increase_and_lineage_must_exist_in_same_scope(self):
        record = self.make_record(2)
        with self.database.transaction() as uow:
            uow.memories.append(uow.connection, record)
        with self.assertRaises(MemoryRecordConflict):
            with self.database.transaction() as uow:
                uow.memories.append(uow.connection, self.make_record(1, idempotency_key="older-write"))
        missing = self.make_record(3, supersedes=MemoryVersionRef(MemoryId("missing"), 1))
        with self.assertRaises(ValueError):
            with self.database.transaction() as uow:
                uow.memories.append(uow.connection, missing)
        other_scope = ScopeRef(ScopeType.WORKSPACE, WorkspaceId("workspace-2"))
        other = self.make_record(memory_id=MemoryId("other"), scope=other_scope)
        with self.database.transaction() as uow:
            uow.memories.append(uow.connection, other)
        cross_scope = self.make_record(3, supersedes=MemoryVersionRef(other.memory_id, 1))
        with self.assertRaises(ValueError):
            with self.database.transaction() as uow:
                uow.memories.append(uow.connection, cross_scope)

    def test_tombstone_denies_all_normal_reads_and_prevents_future_writes(self):
        record = self.make_record()
        tombstone = self.make_record(2, status=MemoryStatus.TOMBSTONED, claim="tombstone")
        with self.database.transaction() as uow:
            uow.memories.append(uow.connection, record)
            uow.memories.append(uow.connection, tombstone)
        with self.database.transaction() as uow:
            self.assertIsNone(uow.memories.get_record(uow.connection, record.memory_id, 1))
            self.assertIsNone(uow.memories.get_latest(uow.connection, record.memory_id))
            self.assertEqual(uow.memories.get_latest(uow.connection, record.memory_id, include_tombstoned=True), tombstone)
        with self.assertRaises(MemoryRecordConflict):
            with self.database.transaction() as uow:
                uow.memories.append(uow.connection, self.make_record(3, claim="resurrected"))

    def test_scope_listing_returns_latest_record_and_hides_tombstoned_identity(self):
        first = self.make_record()
        latest = self.make_record(2, claim="latest")
        other_scope = ScopeRef(ScopeType.TASK, __import__("age_new.domain", fromlist=["TaskId"]).TaskId("task-1"))
        other = self.make_record(memory_id=MemoryId("memory-other"), scope=other_scope, idempotency_key="other-scope")
        tombstone = self.make_record(memory_id=MemoryId("memory-deleted"), status=MemoryStatus.TOMBSTONED, idempotency_key="deleted")
        with self.database.transaction() as uow:
            for record in (first, latest, other, tombstone):
                uow.memories.append(uow.connection, record)
        with self.database.transaction() as uow:
            listed = uow.memories.list_latest(uow.connection, self.scope)
        self.assertEqual(listed, (latest,))

    def test_memory_tables_are_append_only(self):
        record = self.make_record()
        with self.database.transaction() as uow:
            uow.memories.append(uow.connection, record)
        with self.assertRaises(sqlite3.IntegrityError):
            with self.database.transaction() as uow:
                uow.connection.execute("UPDATE memory_records SET claim = 'rewritten'")
        with self.assertRaises(sqlite3.IntegrityError):
            with self.database.transaction() as uow:
                uow.connection.execute("DELETE FROM memory_evidence_refs")

    def test_memory_writes_require_transaction(self):
        connection = self.database._connect()
        try:
            from age_new.persistence.memory_repository import MemoryRepository
            with self.assertRaises(RuntimeError):
                MemoryRepository().append(connection, self.make_record())
        finally:
            connection.close()


if __name__ == "__main__":
    unittest.main()
