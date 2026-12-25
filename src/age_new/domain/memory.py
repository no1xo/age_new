"""Immutable, scoped memory record contracts and explicit version lineage."""
from __future__ import annotations
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
import re
from .evidence import EvidenceGrade, EvidenceRef, _aware, _interval
from .graph import ScopeRef
from .ids import MemoryId

class MemoryRecordType(StrEnum):
    OBSERVED_FACT = "observed_fact"
    USER_INSTRUCTION = "user_instruction"
    USER_PREFERENCE = "user_preference"
    DECISION = "decision"
    HYPOTHESIS = "hypothesis"
    INFERENCE = "inference"
    SUMMARY = "summary"

class MemoryStatus(StrEnum):
    ACTIVE = "active"
    CONFLICTED = "conflicted"
    SUPERSEDED = "superseded"
    RETRACTED = "retracted"
    TOMBSTONED = "tombstoned"

@dataclass(frozen=True, slots=True)
class MemoryVersionRef:
    memory_id: MemoryId
    record_version: int
    def __post_init__(self) -> None:
        if not isinstance(self.memory_id, MemoryId):
            raise TypeError("memory_id must be MemoryId")
        if isinstance(self.record_version, bool) or not isinstance(self.record_version, int) or self.record_version < 1:
            raise ValueError("record_version must be a positive integer")

@dataclass(frozen=True, slots=True)
class MemoryRecord:
    memory_id: MemoryId
    record_version: int
    record_type: MemoryRecordType
    scope: ScopeRef
    subject: str
    predicate: str
    claim: str
    evidence_refs: tuple[EvidenceRef, ...]
    evidence_grade: EvidenceGrade
    created_at: datetime
    observed_at: datetime
    created_by: str
    idempotency_key: str
    status: MemoryStatus = MemoryStatus.ACTIVE
    valid_from: datetime | None = None
    valid_until: datetime | None = None
    supersedes: MemoryVersionRef | None = None
    retracts: MemoryVersionRef | None = None
    def __post_init__(self) -> None:
        if not isinstance(self.memory_id, MemoryId):
            raise TypeError("memory_id must be MemoryId")
        if isinstance(self.record_version, bool) or not isinstance(self.record_version, int) or self.record_version < 1:
            raise ValueError("record_version must be a positive integer")
        if not isinstance(self.record_type, MemoryRecordType):
            raise TypeError("record_type must be MemoryRecordType")
        if not isinstance(self.scope, ScopeRef):
            raise TypeError("scope must be ScopeRef")
        for name in ("subject", "predicate", "claim", "created_by", "idempotency_key"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} must be non-empty")
        if len(self.idempotency_key) > 256 or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,255}", self.idempotency_key):
            raise ValueError("idempotency_key must contain 1-256 safe characters")
        if not isinstance(self.evidence_grade, EvidenceGrade):
            raise TypeError("evidence_grade must be EvidenceGrade")
        refs = tuple(self.evidence_refs)
        if not refs or any(not isinstance(item, EvidenceRef) for item in refs):
            raise ValueError("memory records require one or more typed evidence references")
        evidence_ids = [item.evidence_id for item in refs]
        if len(evidence_ids) != len(set(evidence_ids)):
            raise ValueError("evidence references must be unique")
        object.__setattr__(self, "evidence_refs", refs)
        if not isinstance(self.status, MemoryStatus):
            raise TypeError("status must be MemoryStatus")
        if self.supersedes is not None and not isinstance(self.supersedes, MemoryVersionRef):
            raise TypeError("supersedes must be MemoryVersionRef")
        if self.retracts is not None and not isinstance(self.retracts, MemoryVersionRef):
            raise TypeError("retracts must be MemoryVersionRef")
        for relation in (self.supersedes, self.retracts):
            if relation is not None and relation.memory_id == self.memory_id and relation.record_version >= self.record_version:
                raise ValueError("a memory version can only supersede/retract an earlier version")
        object.__setattr__(self, "created_at", _aware(self.created_at, "created_at"))
        object.__setattr__(self, "observed_at", _aware(self.observed_at, "observed_at"))
        if self.valid_from is not None:
            object.__setattr__(self, "valid_from", _aware(self.valid_from, "valid_from"))
        if self.valid_until is not None:
            object.__setattr__(self, "valid_until", _aware(self.valid_until, "valid_until"))
        _interval(self.valid_from, self.valid_until)
