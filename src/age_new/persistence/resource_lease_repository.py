"""Durable shared/exclusive resource lease repository."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import sqlite3

from age_new.domain.ids import (
    AgentId,
    AttemptId,
    ExecutionSessionId,
    ResourceId,
    ResourceLeaseId,
    TaskId,
    WorkspaceId,
)
from age_new.domain.leases import LeaseStatus
from age_new.domain.resource_leases import (
    ResourceAccessMode,
    ResourceKind,
    ResourceLease,
)


@dataclass(frozen=True, slots=True)
class ResourceLeaseRecord:
    lease: ResourceLease
    version: int


class ResourceLeaseRepository:
    @staticmethod
    def _require_transaction(connection: sqlite3.Connection) -> None:
        if not connection.in_transaction:
            raise RuntimeError("resource lease writes require an active unit-of-work transaction")

    @staticmethod
    def _from_row(row: sqlite3.Row) -> ResourceLeaseRecord:
        lease = ResourceLease(
            lease_id=ResourceLeaseId(row["lease_id"]),
            resource_id=ResourceId(row["resource_id"]),
            resource_kind=ResourceKind(row["resource_kind"]),
            workspace_id=WorkspaceId(row["workspace_id"]),
            task_id=TaskId(row["task_id"]),
            agent_id=AgentId(row["agent_id"]),
            attempt_id=AttemptId(row["attempt_id"]),
            execution_session_id=ExecutionSessionId(row["execution_session_id"]),
            access_mode=ResourceAccessMode(row["access_mode"]),
            fencing_token=row["fencing_token"],
            status=LeaseStatus(row["status"]),
            issued_at=datetime.fromisoformat(row["issued_at"]),
            heartbeat_at=datetime.fromisoformat(row["heartbeat_at"]),
            expires_at=datetime.fromisoformat(row["expires_at"]),
            closed_at=datetime.fromisoformat(row["closed_at"]) if row["closed_at"] else None,
            version=row["version"],
        )
        return ResourceLeaseRecord(lease=lease, version=row["version"])

    def get(
        self, connection: sqlite3.Connection, lease_id: ResourceLeaseId,
    ) -> ResourceLeaseRecord | None:
        if not isinstance(lease_id, ResourceLeaseId):
            raise TypeError("lease_id must be ResourceLeaseId")
        row = connection.execute(
            "SELECT * FROM resource_leases WHERE lease_id = ?",
            (str(lease_id),),
        ).fetchone()
        return self._from_row(row) if row is not None else None

    def resource_kind_for(
        self,
        connection: sqlite3.Connection,
        workspace_id: WorkspaceId,
        resource_id: ResourceId,
    ) -> ResourceKind | None:
        row = connection.execute(
            """
            SELECT resource_kind FROM resource_leases
            WHERE workspace_id = ? AND resource_id = ?
            ORDER BY fencing_token ASC LIMIT 1
            """,
            (str(workspace_id), str(resource_id)),
        ).fetchone()
        return ResourceKind(row["resource_kind"]) if row is not None else None

    def active_for_resource(
        self,
        connection: sqlite3.Connection,
        workspace_id: WorkspaceId,
        resource_id: ResourceId,
    ) -> tuple[ResourceLeaseRecord, ...]:
        rows = connection.execute(
            """
            SELECT * FROM resource_leases
            WHERE workspace_id = ? AND resource_id = ? AND status = 'active'
            ORDER BY fencing_token ASC
            """,
            (str(workspace_id), str(resource_id)),
        ).fetchall()
        return tuple(self._from_row(row) for row in rows)

    def active_for_task(
        self, connection: sqlite3.Connection, task_id: TaskId,
    ) -> tuple[ResourceLeaseRecord, ...]:
        rows = connection.execute(
            """
            SELECT * FROM resource_leases
            WHERE task_id = ? AND status = 'active'
            ORDER BY workspace_id, resource_id, fencing_token
            """,
            (str(task_id),),
        ).fetchall()
        return tuple(self._from_row(row) for row in rows)

    def next_fencing_token(
        self,
        connection: sqlite3.Connection,
        workspace_id: WorkspaceId,
        resource_id: ResourceId,
    ) -> int:
        row = connection.execute(
            """
            SELECT COALESCE(MAX(fencing_token), 0) + 1 AS next_token
            FROM resource_leases
            WHERE workspace_id = ? AND resource_id = ?
            """,
            (str(workspace_id), str(resource_id)),
        ).fetchone()
        return row["next_token"]

    def create(
        self, connection: sqlite3.Connection, lease: ResourceLease,
    ) -> ResourceLeaseRecord:
        self._require_transaction(connection)
        if not isinstance(lease, ResourceLease):
            raise TypeError("lease must be ResourceLease")
        connection.execute(
            """
            INSERT INTO resource_leases (
                lease_id, resource_id, resource_kind, workspace_id, task_id,
                agent_id, attempt_id, execution_session_id, access_mode,
                fencing_token, status, issued_at, heartbeat_at, expires_at,
                closed_at, version
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(lease.lease_id), str(lease.resource_id), lease.resource_kind.value,
                str(lease.workspace_id), str(lease.task_id), str(lease.agent_id),
                str(lease.attempt_id), str(lease.execution_session_id),
                lease.access_mode.value, lease.fencing_token, lease.status.value,
                lease.issued_at.isoformat(), lease.heartbeat_at.isoformat(),
                lease.expires_at.isoformat(),
                lease.closed_at.isoformat() if lease.closed_at else None,
                lease.version,
            ),
        )
        return ResourceLeaseRecord(lease=lease, version=lease.version)

    def update(
        self,
        connection: sqlite3.Connection,
        lease: ResourceLease,
        *,
        expected_version: int,
    ) -> ResourceLeaseRecord:
        self._require_transaction(connection)
        current = self.get(connection, lease.lease_id)
        if current is None:
            raise KeyError("resource lease does not exist")
        if current.version != expected_version:
            raise RuntimeError("resource lease version conflict")
        if lease.version != expected_version + 1:
            raise ValueError("resource lease version must increment exactly once")
        if (
            lease.resource_id != current.lease.resource_id
            or lease.resource_kind != current.lease.resource_kind
            or lease.workspace_id != current.lease.workspace_id
            or lease.task_id != current.lease.task_id
            or lease.agent_id != current.lease.agent_id
            or lease.attempt_id != current.lease.attempt_id
            or lease.execution_session_id != current.lease.execution_session_id
            or lease.access_mode != current.lease.access_mode
            or lease.fencing_token != current.lease.fencing_token
            or lease.issued_at != current.lease.issued_at
        ):
            raise ValueError("resource lease identity, mode, and fencing token are immutable")
        cursor = connection.execute(
            """
            UPDATE resource_leases
            SET status = ?, heartbeat_at = ?, expires_at = ?, closed_at = ?, version = version + 1
            WHERE lease_id = ? AND version = ?
            """,
            (
                lease.status.value, lease.heartbeat_at.isoformat(),
                lease.expires_at.isoformat(),
                lease.closed_at.isoformat() if lease.closed_at else None,
                str(lease.lease_id), expected_version,
            ),
        )
        if cursor.rowcount != 1:
            raise RuntimeError("resource lease changed during update")
        return ResourceLeaseRecord(lease=lease, version=expected_version + 1)

    def due(
        self,
        connection: sqlite3.Connection,
        *,
        now: datetime,
        limit: int,
    ) -> tuple[ResourceLeaseRecord, ...]:
        rows = connection.execute(
            """
            SELECT * FROM resource_leases
            WHERE status = 'active' AND expires_at <= ?
            ORDER BY expires_at ASC, workspace_id ASC, resource_id ASC, fencing_token ASC
            LIMIT ?
            """,
            (now.isoformat(), limit),
        ).fetchall()
        return tuple(self._from_row(row) for row in rows)
