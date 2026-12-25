"""SQLite persistence for fenced Task execution leases."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import sqlite3

from age_new.domain.ids import AgentId, AttemptId, ExecutionSessionId, LeaseId, TaskId
from age_new.domain.leases import LeaseStatus, TaskLease
from age_new.domain.tasks import Task, TaskState
from age_new.persistence.task_repository import TaskRecord


@dataclass(frozen=True, slots=True)
class TaskLeaseRecord:
    lease: TaskLease
    version: int


class TaskLeaseRepository:
    @staticmethod
    def _require_transaction(connection: sqlite3.Connection) -> None:
        if not connection.in_transaction:
            raise RuntimeError("Task lease writes require an active unit-of-work transaction")

    @staticmethod
    def _from_row(row: sqlite3.Row) -> TaskLeaseRecord:
        lease = TaskLease(
            lease_id=LeaseId(row["lease_id"]),
            task_id=TaskId(row["task_id"]),
            agent_id=AgentId(row["agent_id"]),
            attempt_id=AttemptId(row["attempt_id"]),
            execution_session_id=ExecutionSessionId(row["execution_session_id"]),
            fencing_token=row["fencing_token"],
            status=LeaseStatus(row["status"]),
            issued_at=datetime.fromisoformat(row["issued_at"]),
            heartbeat_at=datetime.fromisoformat(row["heartbeat_at"]),
            expires_at=datetime.fromisoformat(row["expires_at"]),
            closed_at=datetime.fromisoformat(row["closed_at"]) if row["closed_at"] else None,
            version=row["version"],
        )
        return TaskLeaseRecord(lease=lease, version=row["version"])

    def get(self, connection: sqlite3.Connection, lease_id: LeaseId) -> TaskLeaseRecord | None:
        if not isinstance(lease_id, LeaseId):
            raise TypeError("lease_id must be LeaseId")
        row = connection.execute(
            "SELECT * FROM task_leases WHERE lease_id = ?", (str(lease_id),)
        ).fetchone()
        return self._from_row(row) if row is not None else None

    def active_for_task(
        self, connection: sqlite3.Connection, task_id: TaskId
    ) -> TaskLeaseRecord | None:
        row = connection.execute(
            "SELECT * FROM task_leases WHERE task_id = ? AND status = 'active'",
            (str(task_id),),
        ).fetchone()
        return self._from_row(row) if row is not None else None

    def list_due_active(
        self,
        connection: sqlite3.Connection,
        *,
        now: datetime,
        limit: int,
    ) -> tuple[TaskLeaseRecord, ...]:
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("lease expiry time must be timezone-aware")
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError("limit must be a positive integer")
        rows = connection.execute(
            """
            SELECT * FROM task_leases
            WHERE status = 'active' AND expires_at <= ?
            ORDER BY expires_at ASC, task_id ASC, lease_id ASC
            LIMIT ?
            """,
            (now.astimezone(timezone.utc).isoformat(), limit),
        ).fetchall()
        return tuple(self._from_row(row) for row in rows)

    def latest_for_task(
        self, connection: sqlite3.Connection, task_id: TaskId,
    ) -> TaskLeaseRecord | None:
        if not isinstance(task_id, TaskId):
            raise TypeError("task_id must be TaskId")
        row = connection.execute(
            """
            SELECT * FROM task_leases
            WHERE task_id = ?
            ORDER BY fencing_token DESC
            LIMIT 1
            """,
            (str(task_id),),
        ).fetchone()
        return self._from_row(row) if row is not None else None

    def next_fencing_token(self, connection: sqlite3.Connection, task_id: TaskId) -> int:
        row = connection.execute(
            "SELECT COALESCE(MAX(fencing_token), 0) + 1 AS next_token FROM task_leases WHERE task_id = ?",
            (str(task_id),),
        ).fetchone()
        return row["next_token"]

    def create(self, connection: sqlite3.Connection, lease: TaskLease) -> TaskLeaseRecord:
        self._require_transaction(connection)
        if not isinstance(lease, TaskLease):
            raise TypeError("lease must be TaskLease")
        connection.execute(
            """
            INSERT INTO task_leases (
                lease_id, task_id, agent_id, attempt_id, execution_session_id,
                fencing_token, status, issued_at, heartbeat_at, expires_at,
                closed_at, version
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(lease.lease_id), str(lease.task_id), str(lease.agent_id),
                str(lease.attempt_id), str(lease.execution_session_id),
                lease.fencing_token, lease.status.value, lease.issued_at.isoformat(),
                lease.heartbeat_at.isoformat(), lease.expires_at.isoformat(),
                lease.closed_at.isoformat() if lease.closed_at else None, lease.version,
            ),
        )
        return TaskLeaseRecord(lease=lease, version=lease.version)

    def update(self, connection: sqlite3.Connection, lease: TaskLease, *, expected_version: int) -> TaskLeaseRecord:
        self._require_transaction(connection)
        current = self.get(connection, lease.lease_id)
        if current is None:
            raise KeyError("Task lease does not exist")
        if current.version != expected_version:
            raise RuntimeError("Task lease version conflict")
        if lease.version != expected_version + 1:
            raise ValueError("Task lease version must increment exactly once")
        if (
            lease.task_id != current.lease.task_id
            or lease.agent_id != current.lease.agent_id
            or lease.attempt_id != current.lease.attempt_id
            or lease.execution_session_id != current.lease.execution_session_id
            or lease.fencing_token != current.lease.fencing_token
            or lease.issued_at != current.lease.issued_at
        ):
            raise ValueError("Task lease identity and fencing token are immutable")
        cursor = connection.execute(
            """
            UPDATE task_leases
            SET status = ?, heartbeat_at = ?, expires_at = ?, closed_at = ?, version = version + 1
            WHERE lease_id = ? AND version = ?
            """,
            (
                lease.status.value, lease.heartbeat_at.isoformat(), lease.expires_at.isoformat(),
                lease.closed_at.isoformat() if lease.closed_at else None,
                str(lease.lease_id), expected_version,
            ),
        )
        if cursor.rowcount != 1:
            raise RuntimeError("Task lease changed during update")
        return TaskLeaseRecord(lease=lease, version=expected_version + 1)

    def revoke_active_for_task(
        self,
        connection: sqlite3.Connection,
        task_id: TaskId,
        *,
        at: datetime,
    ) -> TaskLeaseRecord | None:
        current = self.active_for_task(connection, task_id)
        if current is None:
            return None
        revoked = current.lease.close(LeaseStatus.REVOKED, at=at)
        return self.update(connection, revoked, expected_version=current.version)

    def validate(
        self,
        connection: sqlite3.Connection,
        task: Task,
        lease_id: LeaseId,
        fencing_token: int,
        *,
        now: datetime,
    ) -> TaskLeaseRecord:
        record = self.get(connection, lease_id)
        if record is None:
            raise ValueError("Task lease does not exist")
        lease = record.lease
        if lease.status is not LeaseStatus.ACTIVE:
            raise ValueError("Task lease is not active")
        if lease.fencing_token != fencing_token:
            raise ValueError("stale Task lease fencing token")
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("lease validation time must be timezone-aware")
        now = now.astimezone(timezone.utc)
        if now < lease.issued_at:
            raise ValueError("Task lease is not yet valid")
        if now >= lease.expires_at:
            raise ValueError("Task lease has expired")
        if (
            lease.task_id != task.contract.task_id
            or lease.agent_id != task.assigned_agent_id
            or lease.attempt_id != task.attempt_id
            or lease.execution_session_id != task.execution_session_id
        ):
            raise ValueError("Task lease ownership or attempt identity does not match")
        if task.state not in {
            TaskState.ASSIGNED, TaskState.RUNNING,
            TaskState.CHECKPOINTING, TaskState.RECOVERING,
        }:
            raise ValueError("Task state does not permit an execution lease")
        return record
