"""Scoped, append-only SQLite repository for versioned memory and provenance."""
from __future__ import annotations

from datetime import datetime
import sqlite3

from age_new.domain.evidence import EvidenceGrade, EvidenceRef
from age_new.domain.graph import ScopeRef, ScopeType
from age_new.domain.ids import AgentId, EvidenceId, MemoryId, TaskId, WorkspaceId
from age_new.domain.memory import (
    MemoryRecord, MemoryRecordType, MemoryStatus, MemoryVersionRef,
)


class MemoryRecordConflict(RuntimeError):
    """An immutable memory version identifier was reused for different content."""


class MemoryIdempotencyConflict(RuntimeError):
    """An idempotency key was reused for a different memory write."""


def _require_transaction(connection: sqlite3.Connection) -> None:
    if not connection.in_transaction:
        raise RuntimeError("memory writes require an active unit-of-work transaction")


def _scope_values(scope: ScopeRef) -> tuple[str, str | None]:
    return scope.scope_type.value, str(scope.scope_id) if scope.scope_id is not None else None


def _scope_from_row(row: sqlite3.Row) -> ScopeRef:
    scope_type = ScopeType(row["scope_type"])
    scope_id = row["scope_id"]
    if scope_type is ScopeType.AGENT_LOCAL:
        typed_id = AgentId(scope_id)
    elif scope_type is ScopeType.TASK:
        typed_id = TaskId(scope_id)
    elif scope_type is ScopeType.WORKSPACE:
        typed_id = WorkspaceId(scope_id)
    else:
        typed_id = None
    return ScopeRef(scope_type, typed_id)


def _optional_datetime(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value is not None else None


class MemoryRepository:
    """Stores immutable memory versions and denies normal reads after tombstoning."""

    def append(self, connection: sqlite3.Connection, record: MemoryRecord) -> bool:
        if not isinstance(record, MemoryRecord):
            raise TypeError("record must be MemoryRecord")
        _require_transaction(connection)
        existing = self.get_record(
            connection, record.memory_id, record.record_version, include_tombstoned=True
        )
        if existing is not None:
            if existing == record:
                return False
            raise MemoryRecordConflict("memory version already identifies different content")

        scope_type, scope_id = _scope_values(record.scope)
        key_row = connection.execute(
            """SELECT memory_id, record_version FROM memory_records
               WHERE scope_type = ? AND COALESCE(scope_id, '') = COALESCE(?, '')
                 AND idempotency_key = ?""",
            (scope_type, scope_id, record.idempotency_key),
        ).fetchone()
        if key_row is not None:
            raise MemoryIdempotencyConflict("idempotency key already belongs to another memory write")

        latest = connection.execute(
            "SELECT record_version, status FROM memory_records WHERE memory_id = ? ORDER BY record_version DESC LIMIT 1",
            (str(record.memory_id),),
        ).fetchone()
        if latest is not None:
            if latest["status"] == MemoryStatus.TOMBSTONED.value:
                raise MemoryRecordConflict("tombstoned memory identity cannot be written again")
            if record.record_version <= latest["record_version"]:
                raise MemoryRecordConflict("new memory versions must increase monotonically")

        for relation in (record.supersedes, record.retracts):
            if relation is None:
                continue
            target = connection.execute(
                """SELECT scope_type, scope_id FROM memory_records
                   WHERE memory_id = ? AND record_version = ?""",
                (str(relation.memory_id), relation.record_version),
            ).fetchone()
            if target is None:
                raise ValueError("memory version lineage must reference an existing record")
            if _scope_from_row(target) != record.scope:
                raise ValueError("memory version lineage cannot cross scopes")

        connection.execute(
            """INSERT INTO memory_records (
                memory_id, record_version, record_type, scope_type, scope_id,
                subject, predicate, claim, evidence_grade, created_at, observed_at,
                created_by, idempotency_key, status, valid_from, valid_until,
                supersedes_memory_id, supersedes_record_version,
                retracts_memory_id, retracts_record_version
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                str(record.memory_id), record.record_version, record.record_type.value,
                scope_type, scope_id, record.subject, record.predicate, record.claim,
                record.evidence_grade.value, record.created_at.isoformat(),
                record.observed_at.isoformat(), record.created_by, record.idempotency_key,
                record.status.value, record.valid_from.isoformat() if record.valid_from else None,
                record.valid_until.isoformat() if record.valid_until else None,
                str(record.supersedes.memory_id) if record.supersedes else None,
                record.supersedes.record_version if record.supersedes else None,
                str(record.retracts.memory_id) if record.retracts else None,
                record.retracts.record_version if record.retracts else None,
            ),
        )
        for evidence in record.evidence_refs:
            connection.execute(
                """INSERT INTO memory_evidence_refs (
                    memory_id, record_version, evidence_id, source_ref, evidence_grade,
                    observed_at, valid_from, valid_until
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    str(record.memory_id), record.record_version, str(evidence.evidence_id),
                    evidence.source_ref, evidence.evidence_grade.value,
                    evidence.observed_at.isoformat(),
                    evidence.valid_from.isoformat() if evidence.valid_from else None,
                    evidence.valid_until.isoformat() if evidence.valid_until else None,
                ),
            )
        return True

    def get_record(
        self, connection: sqlite3.Connection, memory_id: MemoryId, record_version: int,
        *, include_tombstoned: bool = False,
    ) -> MemoryRecord | None:
        if not isinstance(memory_id, MemoryId):
            raise TypeError("memory_id must be MemoryId")
        if isinstance(record_version, bool) or not isinstance(record_version, int) or record_version < 1:
            raise ValueError("record_version must be a positive integer")
        if not isinstance(include_tombstoned, bool):
            raise TypeError("include_tombstoned must be bool")
        if not include_tombstoned:
            tombstone = connection.execute(
                "SELECT 1 FROM memory_records WHERE memory_id = ? AND status = ? LIMIT 1",
                (str(memory_id), MemoryStatus.TOMBSTONED.value),
            ).fetchone()
            if tombstone is not None:
                return None
        row = connection.execute(
            "SELECT * FROM memory_records WHERE memory_id = ? AND record_version = ?",
            (str(memory_id), record_version),
        ).fetchone()
        return self._record_from_row(connection, row) if row is not None else None

    def get_latest(
        self, connection: sqlite3.Connection, memory_id: MemoryId, *,
        include_tombstoned: bool = False,
    ) -> MemoryRecord | None:
        if not isinstance(memory_id, MemoryId):
            raise TypeError("memory_id must be MemoryId")
        row = connection.execute(
            "SELECT record_version FROM memory_records WHERE memory_id = ? ORDER BY record_version DESC LIMIT 1",
            (str(memory_id),),
        ).fetchone()
        if row is None:
            return None
        return self.get_record(
            connection, memory_id, row["record_version"], include_tombstoned=include_tombstoned
        )

    def list_latest(
        self, connection: sqlite3.Connection, scope: ScopeRef, *,
        include_tombstoned: bool = False, limit: int = 100,
        after_memory_id: MemoryId | None = None,
    ) -> tuple[MemoryRecord, ...]:
        if not isinstance(scope, ScopeRef):
            raise TypeError("scope must be ScopeRef")
        if not isinstance(include_tombstoned, bool):
            raise TypeError("include_tombstoned must be bool")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1_000:
            raise ValueError("limit must be between 1 and 1000")
        if after_memory_id is not None and not isinstance(after_memory_id, MemoryId):
            raise TypeError("after_memory_id must be MemoryId")
        scope_type, scope_id = _scope_values(scope)
        sql = """SELECT m.* FROM memory_records AS m
                 JOIN (SELECT memory_id, MAX(record_version) AS latest_version
                       FROM memory_records GROUP BY memory_id) AS latest
                   ON latest.memory_id = m.memory_id AND latest.latest_version = m.record_version
                 WHERE m.scope_type = ? AND m.scope_id IS ?"""
        params: list[object] = [scope_type, scope_id]
        if not include_tombstoned:
            sql += " AND m.status <> ?"
            params.append(MemoryStatus.TOMBSTONED.value)
        if after_memory_id is not None:
            sql += " AND m.memory_id > ?"
            params.append(str(after_memory_id))
        sql += " ORDER BY m.memory_id ASC LIMIT ?"
        params.append(limit)
        rows = connection.execute(sql, params).fetchall()
        return tuple(self._record_from_row(connection, row) for row in rows)

    @staticmethod
    def _record_from_row(connection: sqlite3.Connection, row: sqlite3.Row) -> MemoryRecord:
        evidence_rows = connection.execute(
            """SELECT * FROM memory_evidence_refs
               WHERE memory_id = ? AND record_version = ? ORDER BY evidence_id ASC""",
            (row["memory_id"], row["record_version"]),
        ).fetchall()
        evidence = tuple(
            EvidenceRef(
                evidence_id=EvidenceId(item["evidence_id"]),
                source_ref=item["source_ref"],
                evidence_grade=EvidenceGrade(item["evidence_grade"]),
                observed_at=datetime.fromisoformat(item["observed_at"]),
                valid_from=_optional_datetime(item["valid_from"]),
                valid_until=_optional_datetime(item["valid_until"]),
            )
            for item in evidence_rows
        )
        supersedes = (
            MemoryVersionRef(MemoryId(row["supersedes_memory_id"]), row["supersedes_record_version"])
            if row["supersedes_memory_id"] is not None else None
        )
        retracts = (
            MemoryVersionRef(MemoryId(row["retracts_memory_id"]), row["retracts_record_version"])
            if row["retracts_memory_id"] is not None else None
        )
        return MemoryRecord(
            memory_id=MemoryId(row["memory_id"]), record_version=row["record_version"],
            record_type=MemoryRecordType(row["record_type"]), scope=_scope_from_row(row),
            subject=row["subject"], predicate=row["predicate"], claim=row["claim"],
            evidence_refs=evidence, evidence_grade=EvidenceGrade(row["evidence_grade"]),
            created_at=datetime.fromisoformat(row["created_at"]),
            observed_at=datetime.fromisoformat(row["observed_at"]), created_by=row["created_by"],
            idempotency_key=row["idempotency_key"], status=MemoryStatus(row["status"]),
            valid_from=_optional_datetime(row["valid_from"]),
            valid_until=_optional_datetime(row["valid_until"]),
            supersedes=supersedes, retracts=retracts,
        )
