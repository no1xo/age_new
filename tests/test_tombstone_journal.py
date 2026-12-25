import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

from age_new.domain import (
    EvidenceGrade, EvidenceId, EvidenceRef, EventId, MemoryId, MemoryRecord,
    MemoryRecordType, MemoryStatus, WorkspaceId,
)
from age_new.domain.events import DomainEvent
from age_new.domain.graph import ScopeRef, ScopeType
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

    def test_missing_and_empty_journal_fail_closed_on_read(self):
        self.path.unlink()
        with self.assertRaises(TombstoneJournalError):
            self.journal.read_all()
        self.path.touch()
        with self.assertRaises(TombstoneJournalError):
            self.journal.read_all()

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
