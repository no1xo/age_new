"""Idempotency-aware journal for side-effecting execution operations."""
from __future__ import annotations

from dataclasses import dataclass, field
from collections.abc import Mapping
from datetime import datetime, timezone
from enum import StrEnum
import re
import sqlite3

from age_new.domain.ids import AttemptId, OperationId, TaskId
from age_new.domain.events import DomainEvent


class OperationStatus(StrEnum):
    PREPARED = "prepared"
    OUTCOME_UNKNOWN = "outcome_unknown"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"


class IdempotencyConflict(RuntimeError):
    """An idempotency key was reused with a different operation request."""


class OperationStateConflict(RuntimeError):
    """An operation status transition is not allowed."""


@dataclass(frozen=True, slots=True)
class OperationIntent:
    operation_id: OperationId
    task_id: TaskId
    attempt_id: AttemptId
    idempotency_key: str
    operation_type: str
    request_hash: str
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    policy_decision_ref: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.operation_id, OperationId):
            raise TypeError("operation_id must be OperationId")
        if not isinstance(self.task_id, TaskId):
            raise TypeError("task_id must be TaskId")
        if not isinstance(self.attempt_id, AttemptId):
            raise TypeError("attempt_id must be AttemptId")
        if not isinstance(self.idempotency_key, str) or not re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9._:-]{0,255}", self.idempotency_key
        ):
            raise ValueError("idempotency_key must be 1-256 safe characters")
        if not isinstance(self.operation_type, str) or not self.operation_type.strip():
            raise ValueError("operation_type must be non-empty")
        if not isinstance(self.request_hash, str) or not re.fullmatch(
            r"[0-9a-f]{64}", self.request_hash
        ):
            raise ValueError("request_hash must be a lowercase SHA-256 hex digest")
        if self.policy_decision_ref is not None and (
            not isinstance(self.policy_decision_ref, str)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,255}", self.policy_decision_ref)
        ):
            raise ValueError("policy_decision_ref must be 1-256 safe characters when supplied")
        if self.created_at.tzinfo is None or self.created_at.utcoffset() is None:
            raise ValueError("created_at must be timezone-aware")
        object.__setattr__(self, "created_at", self.created_at.astimezone(timezone.utc))


@dataclass(frozen=True, slots=True)
class OperationRecord:
    operation_id: OperationId
    task_id: TaskId
    attempt_id: AttemptId
    idempotency_key: str
    operation_type: str
    request_hash: str
    status: OperationStatus
    result_ref: str | None
    error_code: str | None
    created_at: datetime
    updated_at: datetime
    last_event_sequence: int | None = None
    policy_decision_ref: str | None = None


class OperationEnvelopeIntegrityError(RuntimeError):
    """A prepared-operation event is missing or does not match its journal row."""


@dataclass(frozen=True, slots=True)
class OperationExecutionEnvelope:
    operation: OperationRecord
    prepared_event: DomainEvent

    def __post_init__(self) -> None:
        if not isinstance(self.operation, OperationRecord):
            raise TypeError("operation must be OperationRecord")
        if not isinstance(self.prepared_event, DomainEvent):
            raise TypeError("prepared_event must be DomainEvent")
        if self.prepared_event.event_type != "tool.operation_prepared":
            raise OperationEnvelopeIntegrityError("operation envelope event has an unexpected type")
        if self.prepared_event.task_id != self.operation.task_id:
            raise OperationEnvelopeIntegrityError("operation envelope Task binding does not match the journal")
        payload = self.prepared_event.payload
        expected = {
            "operation_id": str(self.operation.operation_id),
            "idempotency_key": self.operation.idempotency_key,
            "arguments_sha256": self.operation.request_hash,
            "policy_decision_ref": self.operation.policy_decision_ref,
        }
        for field_name, expected_value in expected.items():
            if payload.get(field_name) != expected_value:
                raise OperationEnvelopeIntegrityError(
                    "operation envelope does not match journal field: " + field_name
                )
        payload_attempt_id = payload.get("attempt_id")
        if payload_attempt_id is not None and payload_attempt_id != str(self.operation.attempt_id):
            raise OperationEnvelopeIntegrityError("operation envelope attempt binding does not match journal")
        tool_name = payload.get("tool_name")
        tool_version = payload.get("tool_version")
        if not isinstance(tool_name, str) or not isinstance(tool_version, str):
            raise OperationEnvelopeIntegrityError("operation envelope is missing tool identity")
        if self.operation.operation_type != f"tool:{tool_name}@{tool_version}":
            raise OperationEnvelopeIntegrityError("operation envelope tool identity does not match journal")

    @property
    def payload(self) -> Mapping[str, object]:
        return self.prepared_event.payload

    @property
    def event_id(self) -> str:
        return str(self.prepared_event.event_id)

    @property
    def event_sequence(self) -> int:
        return self.prepared_event.sequence


class OperationJournal:
    @staticmethod
    def _require_transaction(connection: sqlite3.Connection) -> None:
        if not connection.in_transaction:
            raise RuntimeError("operation journal writes require an active unit-of-work transaction")

    def prepare(
        self,
        connection: sqlite3.Connection,
        intent: OperationIntent,
        *,
        event_sequence: int | None = None,
    ) -> tuple[OperationRecord, bool]:
        self._require_transaction(connection)
        if not isinstance(intent, OperationIntent):
            raise TypeError("intent must be OperationIntent")
        if event_sequence is not None and (
            isinstance(event_sequence, bool)
            or not isinstance(event_sequence, int)
            or event_sequence < 1
        ):
            raise ValueError("event_sequence must be a positive integer when supplied")
        existing = connection.execute(
            """
            SELECT * FROM operations
            WHERE task_id = ? AND idempotency_key = ?
            """,
            (str(intent.task_id), intent.idempotency_key),
        ).fetchone()
        if existing is not None:
            record = self._from_row(existing)
            if (
                record.operation_type != intent.operation_type
                or record.request_hash != intent.request_hash
                or (
                    intent.policy_decision_ref is not None
                    and record.policy_decision_ref != intent.policy_decision_ref
                )
            ):
                raise IdempotencyConflict(
                    "idempotency key was previously used with a different request"
                )
            return record, False

        now = intent.created_at.isoformat()
        connection.execute(
            """
            INSERT INTO operations (
                operation_id, task_id, attempt_id, idempotency_key,
                operation_type, request_hash, policy_decision_ref, status,
                created_at, updated_at, last_event_sequence
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 'prepared', ?, ?, ?)
            """,
            (
                str(intent.operation_id),
                str(intent.task_id),
                str(intent.attempt_id),
                intent.idempotency_key,
                intent.operation_type,
                intent.request_hash,
                intent.policy_decision_ref,
                now,
                now,
                event_sequence,
            ),
        )
        return (
            OperationRecord(
                operation_id=intent.operation_id,
                task_id=intent.task_id,
                attempt_id=intent.attempt_id,
                idempotency_key=intent.idempotency_key,
                operation_type=intent.operation_type,
                request_hash=intent.request_hash,
                status=OperationStatus.PREPARED,
                result_ref=None,
                error_code=None,
                created_at=intent.created_at,
                updated_at=intent.created_at,
                last_event_sequence=event_sequence,
                policy_decision_ref=intent.policy_decision_ref,
            ),
            True,
        )

    def complete(
        self,
        connection: sqlite3.Connection,
        operation_id: OperationId,
        status: OperationStatus,
        *,
        result_ref: str | None = None,
        error_code: str | None = None,
        event_sequence: int | None = None,
    ) -> tuple[OperationRecord, bool]:
        self._require_transaction(connection)
        if not isinstance(operation_id, OperationId):
            raise TypeError("operation_id must be OperationId")
        if not isinstance(status, OperationStatus):
            raise TypeError("status must be OperationStatus")
        if event_sequence is not None and (
            isinstance(event_sequence, bool)
            or not isinstance(event_sequence, int)
            or event_sequence < 1
        ):
            raise ValueError("event_sequence must be a positive integer when supplied")
        if status not in {
            OperationStatus.OUTCOME_UNKNOWN,
            OperationStatus.SUCCEEDED,
            OperationStatus.FAILED,
            OperationStatus.CANCELLED,
        }:
            raise ValueError("completion status must be a non-prepared operation outcome")
        if result_ref is not None and (not isinstance(result_ref, str) or not result_ref.strip()):
            raise ValueError("result_ref must be non-empty when supplied")
        if error_code is not None and (not isinstance(error_code, str) or not error_code.strip()):
            raise ValueError("error_code must be non-empty when supplied")
        if status in {
            OperationStatus.OUTCOME_UNKNOWN,
            OperationStatus.FAILED,
            OperationStatus.CANCELLED,
        } and error_code is None:
            raise ValueError(f"{status.value} requires an error_code/reason")

        current = self.get(connection, operation_id)
        if current is None:
            raise KeyError("operation does not exist")
        if current.status is status:
            if current.result_ref != result_ref or current.error_code != error_code:
                raise OperationStateConflict("repeated operation outcome has different metadata")
            return current, False

        allowed = {
            OperationStatus.PREPARED: {
                OperationStatus.OUTCOME_UNKNOWN,
                OperationStatus.SUCCEEDED,
                OperationStatus.FAILED,
                OperationStatus.CANCELLED,
            },
            OperationStatus.OUTCOME_UNKNOWN: {
                OperationStatus.SUCCEEDED,
                OperationStatus.FAILED,
                OperationStatus.CANCELLED,
            },
            OperationStatus.SUCCEEDED: set(),
            OperationStatus.FAILED: set(),
            OperationStatus.CANCELLED: set(),
        }
        if status not in allowed[current.status]:
            raise OperationStateConflict(
                f"invalid operation transition: {current.status.value} -> {status.value}"
            )

        updated_at = datetime.now(timezone.utc)
        cursor = connection.execute(
            """
            UPDATE operations
            SET status = ?, result_ref = ?, error_code = ?, updated_at = ?,
                last_event_sequence = COALESCE(?, last_event_sequence)
            WHERE operation_id = ? AND status = ?
            """,
            (
                status.value,
                result_ref,
                error_code,
                updated_at.isoformat(),
                event_sequence,
                str(operation_id),
                current.status.value,
            ),
        )
        if cursor.rowcount != 1:
            raise OperationStateConflict("operation changed during outcome update")
        updated = self.get(connection, operation_id)
        if updated is None:
            raise RuntimeError("operation disappeared during update")
        return updated, True

    def get(
        self, connection: sqlite3.Connection, operation_id: OperationId
    ) -> OperationRecord | None:
        if not isinstance(operation_id, OperationId):
            raise TypeError("operation_id must be OperationId")
        row = connection.execute(
            "SELECT * FROM operations WHERE operation_id = ?", (str(operation_id),)
        ).fetchone()
        return self._from_row(row) if row is not None else None

    def list_for_task(
        self,
        connection: sqlite3.Connection,
        task_id: TaskId,
    ) -> tuple[OperationRecord, ...]:
        if not isinstance(task_id, TaskId):
            raise TypeError("task_id must be TaskId")
        rows = connection.execute(
            """
            SELECT * FROM operations
            WHERE task_id = ?
            ORDER BY created_at ASC, operation_id ASC
            """,
            (str(task_id),),
        ).fetchall()
        return tuple(self._from_row(row) for row in rows)

    def list_unresolved(
        self,
        connection: sqlite3.Connection,
        *,
        task_id: TaskId | None = None,
        limit: int = 100,
    ) -> tuple[OperationRecord, ...]:
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError("limit must be a positive integer")
        if task_id is not None and not isinstance(task_id, TaskId):
            raise TypeError("task_id must be TaskId or None")
        if task_id is None:
            rows = connection.execute(
                """
                SELECT * FROM operations
                WHERE status IN ('prepared', 'outcome_unknown')
                ORDER BY created_at ASC, operation_id ASC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        else:
            rows = connection.execute(
                """
                SELECT * FROM operations
                WHERE task_id = ? AND status IN ('prepared', 'outcome_unknown')
                ORDER BY created_at ASC, operation_id ASC
                LIMIT ?
                """,
                (str(task_id), limit),
            ).fetchall()
        return tuple(self._from_row(row) for row in rows)

    @staticmethod
    def _from_row(row: sqlite3.Row) -> OperationRecord:
        return OperationRecord(
            operation_id=OperationId(row["operation_id"]),
            task_id=TaskId(row["task_id"]),
            attempt_id=AttemptId(row["attempt_id"]),
            idempotency_key=row["idempotency_key"],
            operation_type=row["operation_type"],
            request_hash=row["request_hash"],
            status=OperationStatus(row["status"]),
            result_ref=row["result_ref"],
            error_code=row["error_code"],
            created_at=datetime.fromisoformat(row["created_at"]),
            updated_at=datetime.fromisoformat(row["updated_at"]),
            last_event_sequence=row["last_event_sequence"],
            policy_decision_ref=row["policy_decision_ref"],
        )
