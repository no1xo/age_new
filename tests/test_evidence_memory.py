import unittest
from datetime import datetime, timedelta, timezone
from age_new.domain import EvidenceGrade, EvidenceId, EvidenceRef, MemoryId, MemoryRecord, MemoryRecordType, MemoryStatus, MemoryVersionRef, WorkspaceId
from age_new.domain.graph import ScopeRef, ScopeType

class EvidenceMemoryContractTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)
        self.scope = ScopeRef(ScopeType.WORKSPACE, WorkspaceId("workspace-1"))
        self.evidence = EvidenceRef(EvidenceId("evidence-1"), "conversation:message-7", EvidenceGrade("direct"), self.now)

    def make_record(self, **overrides):
        values = {
            "memory_id": MemoryId("memory-1"), "record_version": 1,
            "record_type": MemoryRecordType.OBSERVED_FACT, "scope": self.scope,
            "subject": "build.pipeline", "predicate": "status", "claim": "passed",
            "evidence_refs": (self.evidence,), "evidence_grade": EvidenceGrade("direct"),
            "created_at": self.now, "observed_at": self.now,
            "created_by": "agent:reviewer", "idempotency_key": "memory-write-1",
        }
        values.update(overrides)
        return MemoryRecord(**values)

    def test_evidence_reference_requires_typed_source_and_grade(self):
        self.assertEqual(self.evidence.source_ref, "conversation:message-7")
        with self.assertRaises(TypeError):
            EvidenceRef("wrong-id", "source:1", EvidenceGrade("direct"), self.now)
        with self.assertRaises(ValueError):
            EvidenceRef(EvidenceId("e2"), " ", EvidenceGrade("direct"), self.now)
        with self.assertRaises(TypeError):
            EvidenceRef(EvidenceId("e3"), "source:3", "direct", self.now)

    def test_evidence_grade_is_open_but_nonempty(self):
        self.assertEqual(EvidenceGrade("policy-defined-grade").value, "policy-defined-grade")
        with self.assertRaises(ValueError):
            EvidenceGrade(" ")
        with self.assertRaises(ValueError):
            EvidenceGrade(" direct ")

    def test_memory_record_requires_scope_claim_and_evidence(self):
        record = self.make_record()
        self.assertEqual(record.scope, self.scope)
        self.assertEqual(record.claim, "passed")
        with self.assertRaises(ValueError):
            self.make_record(claim=" ")
        with self.assertRaises(ValueError):
            self.make_record(evidence_refs=())
        with self.assertRaises(TypeError):
            self.make_record(scope=WorkspaceId("wrong-scope"))

    def test_memory_record_rejects_duplicate_evidence_references(self):
        with self.assertRaises(ValueError):
            self.make_record(evidence_refs=(self.evidence, self.evidence))

    def test_memory_record_types_keep_observation_and_inference_distinct(self):
        observed = self.make_record(record_type=MemoryRecordType.OBSERVED_FACT)
        inferred = self.make_record(record_type=MemoryRecordType.INFERENCE)
        self.assertNotEqual(observed.record_type, inferred.record_type)
        with self.assertRaises(TypeError):
            self.make_record(record_type="observed_fact")

    def test_memory_versions_require_explicit_earlier_lineage(self):
        ref = MemoryVersionRef(MemoryId("memory-1"), 1)
        record = self.make_record(record_version=2, supersedes=ref)
        self.assertEqual(record.supersedes, ref)
        with self.assertRaises(ValueError):
            self.make_record(record_version=1, supersedes=ref)
        with self.assertRaises(ValueError):
            MemoryVersionRef(MemoryId("memory-1"), 0)

    def test_memory_record_status_is_explicit_and_typed(self):
        record = self.make_record(status=MemoryStatus.CONFLICTED)
        self.assertEqual(record.status, MemoryStatus.CONFLICTED)
        with self.assertRaises(TypeError):
            self.make_record(status="active")

    def test_memory_validity_interval_is_timezone_aware_and_ordered(self):
        record = self.make_record(valid_from=self.now, valid_until=self.now + timedelta(days=1))
        self.assertEqual(record.valid_from, self.now)
        with self.assertRaises(ValueError):
            self.make_record(valid_from=self.now, valid_until=self.now - timedelta(seconds=1))
        with self.assertRaises(ValueError):
            self.make_record(observed_at=datetime(2026, 12, 25, 12, 0))

if __name__ == "__main__":
    unittest.main()
