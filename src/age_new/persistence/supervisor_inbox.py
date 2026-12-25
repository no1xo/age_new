"""Durable, idempotent inbox records for Supervisor event decisions."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import StrEnum
import json
import sqlite3

from age_new.domain.ids import EventId, TaskId
from age_new.domain.tasks import TaskState


class SupervisorAction(StrEnum):
    READY_FOR_ADMISSION = "ready_for_admission"
    WAITING_DEPENDENCIES = "waiting_dependencies"
    BLOCKED_DEPENDENCY = "blocked_dependency"
    WAITING_ADMISSION = "waiting_admission"
    ACTIVE_EXECUTION = "active_execution"
    RECOVERY_CANDIDATE = "recovery_candidate"
    RECONCILIATION_REQUIRED = "reconciliation_required"
    MANUAL_INTERVENTION = "manual_intervention"
    WAITING_USER = "waiting_user"
    WAITING_EXTERNAL = "waiting_external"
    BLOCKED = "blocked"
    DEADLINE_EXPIRED = "deadline_expired"
    TERMINAL = "terminal"
    NOT_READY = "not_ready"


@dataclass(frozen=True, slots=True)
class SupervisorDecision:
    event_id: EventId
    task_id: TaskId
    event_sequence: int
    observed_task_version: int
    task_state: TaskState
    action: SupervisorAction
    reason: str
    ready_task_ids: tuple[TaskId, ...] = ()
    processed_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    def __post_init__(self) -> None:
        if not isinstance(self.event_id, EventId) or not isinstance(self.task_id, TaskId):
            raise TypeError("Supervisor decision requires typed EventId and TaskId")
        if isinstance(self.event_sequence, bool) or not isinstance(self.event_sequence, int) or self.event_sequence < 1:
            raise ValueError("event_sequence must be a positive integer")
        if isinstance(self.observed_task_version, bool) or not isinstance(self.observed_task_version, int) or self.observed_task_version < 1:
            raise ValueError("observed_task_version must be a positive integer")
        if not isinstance(self.task_state, TaskState):
            raise TypeError("task_state must be TaskState")
        if not isinstance(self.action, SupervisorAction):
            raise TypeError("action must be SupervisorAction")
        if not isinstance(self.reason, str) or not self.reason.strip():
            raise ValueError("reason must be non-empty")
        ready = tuple(self.ready_task_ids)
        if any(not isinstance(item, TaskId) for item in ready):
            raise TypeError("ready_task_ids must contain TaskId values")
        if len(ready) != len(set(ready)):
            raise ValueError("ready_task_ids must be unique")
        object.__setattr__(self, "ready_task_ids", ready)
        if self.processed_at.tzinfo is None or self.processed_at.utcoffset() is None:
            raise ValueError("processed_at must be timezone-aware")
        object.__setattr__(self, "processed_at", self.processed_at.astimezone(timezone.utc))


@dataclass(frozen=True, slots=True)
class SupervisorInboxRecord:
    decision: SupervisorDecision


class SupervisorInboxRepository:
    @staticmethod
    def _require_transaction(connection: sqlite3.Connection) -> None:
        if not connection.in_transaction:
            raise RuntimeError("Supervisor inbox writes require an active transaction")

    @staticmethod
    def _from_row(row: sqlite3.Row) -> SupervisorInboxRecord:
        decision = SupervisorDecision(
            event_id=EventId(row["event_id"]),
            task_id=TaskId(row["task_id"]),
            event_sequence=row["event_sequence"],
            observed_task_version=row["observed_task_version"],
            task_state=TaskState(row["task_state"]),
            action=SupervisorAction(row["action"]),
            reason=row["reason"],
            ready_task_ids=tuple(TaskId(item) for item in json.loads(row["ready_task_ids_json"])),
            processed_at=datetime.fromisoformat(row["processed_at"]),
        )
        return SupervisorInboxRecord(decision)

    def get(
        self, connection: sqlite3.Connection, event_id: EventId,
    ) -> SupervisorInboxRecord | None:
        if not isinstance(event_id, EventId):
            raise TypeError("event_id must be EventId")
        row = connection.execute(
            "SELECT * FROM supervisor_inbox WHERE event_id = ?",
            (str(event_id),),
        ).fetchone()
        return self._from_row(row) if row is not None else None

    def create(
        self, connection: sqlite3.Connection, decision: SupervisorDecision,
    ) -> SupervisorInboxRecord:
        self._require_transaction(connection)
        if not isinstance(decision, SupervisorDecision):
            raise TypeError("decision must be SupervisorDecision")
        connection.execute(
            """
            INSERT INTO supervisor_inbox (
                event_id, task_id, event_sequence, observed_task_version,
                task_state, action, reason, ready_task_ids_json, processed_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(decision.event_id), str(decision.task_id),
                decision.event_sequence, decision.observed_task_version,
                decision.task_state.value, decision.action.value,
                decision.reason,
                json.dumps([str(item) for item in decision.ready_task_ids], separators=(",", ":")),
                decision.processed_at.isoformat(),
            ),
        )
        return SupervisorInboxRecord(decision)
