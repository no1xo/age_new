"""Fenced, expiring Task execution lease domain contract."""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timezone
from enum import StrEnum

from .ids import AgentId, AttemptId, ExecutionSessionId, LeaseId, TaskId


class LeaseStatus(StrEnum):
    ACTIVE = "active"
    RELEASED = "released"
    EXPIRED = "expired"
    REVOKED = "revoked"


@dataclass(frozen=True, slots=True)
class TaskLease:
    lease_id: LeaseId
    task_id: TaskId
    agent_id: AgentId
    attempt_id: AttemptId
    execution_session_id: ExecutionSessionId
    fencing_token: int
    status: LeaseStatus
    issued_at: datetime
    heartbeat_at: datetime
    expires_at: datetime
    closed_at: datetime | None = None
    version: int = 1

    def __post_init__(self) -> None:
        for name, expected in (
            ("lease_id", LeaseId),
            ("task_id", TaskId),
            ("agent_id", AgentId),
            ("attempt_id", AttemptId),
            ("execution_session_id", ExecutionSessionId),
        ):
            if not isinstance(getattr(self, name), expected):
                raise TypeError(f"{name} must be {expected.__name__}")
        if isinstance(self.fencing_token, bool) or not isinstance(self.fencing_token, int) or self.fencing_token < 1:
            raise ValueError("fencing_token must be a positive integer")
        if not isinstance(self.status, LeaseStatus):
            raise TypeError("status must be LeaseStatus")
        if isinstance(self.version, bool) or not isinstance(self.version, int) or self.version < 1:
            raise ValueError("version must be a positive integer")
        for name in ("issued_at", "heartbeat_at", "expires_at"):
            value = getattr(self, name)
            if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
                raise ValueError(f"{name} must be timezone-aware")
            object.__setattr__(self, name, value.astimezone(timezone.utc))
        if self.closed_at is not None:
            if self.closed_at.tzinfo is None or self.closed_at.utcoffset() is None:
                raise ValueError("closed_at must be timezone-aware")
            object.__setattr__(self, "closed_at", self.closed_at.astimezone(timezone.utc))
        if self.heartbeat_at < self.issued_at or self.expires_at <= self.heartbeat_at:
            raise ValueError("lease timestamps are not monotonic")
        if self.status is LeaseStatus.ACTIVE and self.closed_at is not None:
            raise ValueError("active lease cannot have closed_at")
        if self.status is not LeaseStatus.ACTIVE and self.closed_at is None:
            raise ValueError("closed lease requires closed_at")
        if self.closed_at is not None and self.closed_at < self.heartbeat_at:
            raise ValueError("closed_at cannot precede heartbeat_at")

    def heartbeat(self, *, at: datetime, expires_at: datetime) -> TaskLease:
        if self.status is not LeaseStatus.ACTIVE:
            raise ValueError("only an active lease can be renewed")
        if at.tzinfo is None or at.utcoffset() is None:
            raise ValueError("heartbeat timestamp must be timezone-aware")
        if expires_at.tzinfo is None or expires_at.utcoffset() is None:
            raise ValueError("expiry timestamp must be timezone-aware")
        at = at.astimezone(timezone.utc)
        expires_at = expires_at.astimezone(timezone.utc)
        if at < self.heartbeat_at or at >= self.expires_at:
            raise ValueError("lease is expired or heartbeat timestamp moved backwards")
        if expires_at <= at:
            raise ValueError("new expiry must follow heartbeat")
        return replace(
            self,
            heartbeat_at=at,
            expires_at=expires_at,
            version=self.version + 1,
        )

    def close(self, status: LeaseStatus, *, at: datetime) -> TaskLease:
        if self.status is not LeaseStatus.ACTIVE:
            raise ValueError("only an active lease can be closed")
        if status is LeaseStatus.ACTIVE:
            raise ValueError("closed status must not be ACTIVE")
        if at.tzinfo is None or at.utcoffset() is None:
            raise ValueError("close timestamp must be timezone-aware")
        at = at.astimezone(timezone.utc)
        if at < self.heartbeat_at:
            raise ValueError("close timestamp cannot precede heartbeat")
        return replace(
            self,
            status=status,
            closed_at=at,
            version=self.version + 1,
        )
