"""Typed provenance references shared by graph edges and memory records."""
from __future__ import annotations
from dataclasses import dataclass
from datetime import datetime, timezone
from .ids import EvidenceId

@dataclass(frozen=True, slots=True)
class EvidenceGrade:
    """Open vocabulary grade token; taxonomy is supplied by the evidence policy."""
    value: str
    def __post_init__(self) -> None:
        if not isinstance(self.value, str) or not self.value.strip():
            raise ValueError("evidence grade must be non-empty")
        if self.value != self.value.strip():
            raise ValueError("evidence grade cannot contain surrounding whitespace")

@dataclass(frozen=True, slots=True)
class EvidenceRef:
    evidence_id: EvidenceId
    source_ref: str
    evidence_grade: EvidenceGrade
    observed_at: datetime
    valid_from: datetime | None = None
    valid_until: datetime | None = None
    def __post_init__(self) -> None:
        if not isinstance(self.evidence_id, EvidenceId):
            raise TypeError("evidence_id must be EvidenceId")
        if not isinstance(self.source_ref, str) or not self.source_ref.strip():
            raise ValueError("source_ref must be non-empty")
        if not isinstance(self.evidence_grade, EvidenceGrade):
            raise TypeError("evidence_grade must be EvidenceGrade")
        object.__setattr__(self, "observed_at", _aware(self.observed_at, "observed_at"))
        if self.valid_from is not None:
            object.__setattr__(self, "valid_from", _aware(self.valid_from, "valid_from"))
        if self.valid_until is not None:
            object.__setattr__(self, "valid_until", _aware(self.valid_until, "valid_until"))
        _interval(self.valid_from, self.valid_until)

def _aware(value: datetime, name: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must be a timezone-aware datetime")
    return value.astimezone(timezone.utc)

def _interval(start: datetime | None, end: datetime | None) -> None:
    if start is not None and end is not None and end < start:
        raise ValueError("valid_until cannot precede valid_from")
