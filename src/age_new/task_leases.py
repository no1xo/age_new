"""Lease acquisition, renewal, release, and fencing for Task execution."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import math
from typing import Callable

from age_new.domain.events import DomainEvent
from age_new.domain.ids import AgentId, AttemptId, ExecutionSessionId, LeaseId, TaskId
from age_new.domain.leases import LeaseStatus, TaskLease
from age_new.domain.agents import AgentState
from age_new.domain.tasks import TaskState
from age_new.persistence.database import SQLiteDatabase
from age_new.persistence.task_lease_repository import TaskLeaseRecord


class TaskLeaseError(RuntimeError):
    """Base Task execution lease error."""


class TaskLeaseHeld(TaskLeaseError):
    """Another unexpired execution lease owns this Task."""


class TaskLeaseExpired(TaskLeaseError):
    """The execution lease or Task deadline has expired."""


class TaskLeaseOwnershipError(TaskLeaseError):
    """Task, Agent, attempt, or execution-session ownership does not match."""


class StaleTaskLease(TaskLeaseError):
    """A stale lease ID or fencing token attempted an operation."""


class TaskDeadlineExceeded(TaskLeaseError):
    """The durable Task deadline has passed."""


class TaskLeaseManager:
    """Process-independent durable lease manager; no polling or background worker."""

    def __init__(
        self,
        database: SQLiteDatabase,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        max_ttl_seconds: int = 3600,
    ) -> None:
        if not callable(getattr(database, "transaction", None)):
            raise TypeError("database must provide transaction()")
        if isinstance(max_ttl_seconds, bool) or not isinstance(max_ttl_seconds, int) or max_ttl_seconds < 1:
            raise ValueError("max_ttl_seconds must be a positive integer")
        self.database = database
        self.clock = clock
        self.max_ttl_seconds = max_ttl_seconds

    def _now(self) -> datetime:
        value = self.clock()
        if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("lease clock must return a timezone-aware datetime")
        return value.astimezone(timezone.utc)

    def _ttl(self, value: int | float) -> timedelta:
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise ValueError("ttl_seconds must be a finite number")
        if value <= 0 or value > self.max_ttl_seconds:
            raise ValueError("ttl_seconds is outside the permitted range")
        return timedelta(seconds=value)

    @staticmethod
    def _check_task_deadline(task, now: datetime) -> None:
        deadline = task.contract.deadline
        if deadline is not None and now >= deadline:
            raise TaskDeadlineExceeded("Task deadline has expired")

    @staticmethod
    def _event(
        lease: TaskLease,
        event_type: str,
        sequence: int,
        *,
        workspace_id,
        tab_id,
        conversation_id,
    ) -> DomainEvent:
        return DomainEvent.now(
            event_type=event_type,
            sequence=sequence,
            payload={
                "lease_id": str(lease.lease_id),
                "fencing_token": lease.fencing_token,
                "lease_version": lease.version,
                "status": lease.status.value,
            },
            workspace_id=workspace_id,
            tab_id=tab_id,
            conversation_id=conversation_id,
            task_id=lease.task_id,
            agent_id=lease.agent_id,
        )

    def acquire(
        self,
        task_id: TaskId,
        agent_id: AgentId,
        attempt_id: AttemptId,
        execution_session_id: ExecutionSessionId,
        *,
        ttl_seconds: int | float = 60,
        outbox_destinations: tuple[str, ...] = (),
    ) -> TaskLeaseRecord:
        ttl = self._ttl(ttl_seconds)
        with self.database.transaction() as unit_of_work:
            now = self._now()
            task_record = unit_of_work.get_task(task_id)
            if task_record is None:
                raise TaskLeaseOwnershipError("Task does not exist")
            task = task_record.task
            self._check_task_deadline(task, now)
            if task.state is not TaskState.ASSIGNED:
                raise TaskLeaseOwnershipError("Task must be Assigned before lease acquisition")
            if task.assigned_agent_id != agent_id:
                raise TaskLeaseOwnershipError("Task is not assigned to the requested Agent")
            if task.attempt_id != attempt_id or task.execution_session_id != execution_session_id:
                raise TaskLeaseOwnershipError("attempt or execution-session identity does not match Task")
            agent_record = unit_of_work.get_agent(agent_id)
            if agent_record is None or agent_record.agent.state is not AgentState.ACTIVE:
                raise TaskLeaseOwnershipError("lease acquisition requires an existing ACTIVE Agent")

            active = unit_of_work.get_active_task_lease(task_id)
            if active is not None:
                if now < active.lease.expires_at:
                    raise TaskLeaseHeld("Task already has an unexpired execution lease")
                expired = active.lease.close(LeaseStatus.EXPIRED, at=now)
                unit_of_work.update_task_lease(expired, expected_version=active.version)
                previous_agent = unit_of_work.get_agent(expired.agent_id)
                if previous_agent is not None:
                    expiry_event = self._event(
                        expired, "task.lease_expired",
                        unit_of_work.next_task_event_sequence(task_id),
                        workspace_id=previous_agent.agent.contract.workspace_id,
                        tab_id=previous_agent.agent.contract.tab_id,
                        conversation_id=previous_agent.agent.contract.conversation_id,
                    )
                    unit_of_work.append_event(expiry_event)
                unit_of_work.revoke_resource_leases_for_task(
                    task_id,
                    at=now,
                    reason="task_lease_expired",
                    outbox_destinations=outbox_destinations,
                )

            lease = TaskLease(
                lease_id=LeaseId.new(),
                task_id=task_id,
                agent_id=agent_id,
                attempt_id=attempt_id,
                execution_session_id=execution_session_id,
                fencing_token=unit_of_work.next_task_lease_fencing_token(task_id),
                status=LeaseStatus.ACTIVE,
                issued_at=now,
                heartbeat_at=now,
                expires_at=min(
                    now + ttl,
                    task.contract.deadline or now + ttl,
                ),
            )
            record = unit_of_work.create_task_lease(lease)
            event = self._event(
                lease, "task.lease_acquired",
                unit_of_work.next_task_event_sequence(task_id),
                workspace_id=agent_record.agent.contract.workspace_id,
                tab_id=agent_record.agent.contract.tab_id,
                conversation_id=agent_record.agent.contract.conversation_id,
            )
            unit_of_work.append_event(event, outbox_destinations=outbox_destinations)
            return record

    def expire_due(
        self,
        *,
        limit: int = 100,
        outbox_destinations: tuple[str, ...] = (),
    ) -> tuple[TaskLeaseRecord, ...]:
        """Expire a bounded batch of due leases and append their events atomically.

        This is an explicitly invoked scheduler tick, not a background poller.
        Repeated calls are idempotent because only ACTIVE leases are selected.
        """
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1000:
            raise ValueError("limit must be an integer between 1 and 1000")
        if isinstance(outbox_destinations, str) or any(
            not isinstance(item, str) or not item.strip()
            for item in outbox_destinations
        ):
            raise ValueError("outbox_destinations must contain non-empty strings")
        expired_records = []
        with self.database.transaction() as unit_of_work:
            now = self._now()
            due = unit_of_work.list_due_task_leases(now=now, limit=limit)
            for current in due:
                task_record = unit_of_work.get_task(current.lease.task_id)
                if task_record is None:
                    raise TaskLeaseOwnershipError("expired lease references a missing Task")
                expired = current.lease.close(LeaseStatus.EXPIRED, at=now)
                updated = unit_of_work.update_task_lease(
                    expired, expected_version=current.version,
                )
                event = self._event(
                    expired,
                    "task.lease_expired",
                    unit_of_work.next_task_event_sequence(expired.task_id),
                    workspace_id=task_record.task.contract.workspace_id,
                    tab_id=None,
                    conversation_id=None,
                )
                unit_of_work.append_event(
                    event, outbox_destinations=outbox_destinations,
                )
                unit_of_work.revoke_resource_leases_for_task(
                    expired.task_id,
                    at=now,
                    reason="task_lease_expired",
                    outbox_destinations=outbox_destinations,
                )
                expired_records.append(updated)
        return tuple(expired_records)

    def heartbeat(
        self,
        lease_id: LeaseId,
        fencing_token: int,
        *,
        ttl_seconds: int | float = 60,
        required_until: datetime | None = None,
    ) -> TaskLeaseRecord:
        ttl = self._ttl(ttl_seconds)
        if required_until is not None:
            if (
                not isinstance(required_until, datetime)
                or required_until.tzinfo is None
                or required_until.utcoffset() is None
            ):
                raise ValueError("required_until must be a timezone-aware datetime")
            required_until = required_until.astimezone(timezone.utc)
        with self.database.transaction() as unit_of_work:
            now = self._now()
            renewed_expires_at = now + ttl
            if required_until is not None and renewed_expires_at < required_until:
                raise ValueError("renewed Task lease would expire before required_until")
            current = unit_of_work.get_task_lease(lease_id)
            if current is None:
                raise StaleTaskLease("Task lease does not exist")
            if current.lease.fencing_token != fencing_token:
                raise StaleTaskLease("Task lease fencing token is stale")
            if current.lease.status is not LeaseStatus.ACTIVE:
                raise StaleTaskLease("Task lease is not active")
            task_record = unit_of_work.get_task(current.lease.task_id)
            if task_record is None:
                raise TaskLeaseOwnershipError("leased Task no longer exists")
            self._check_task_deadline(task_record.task, now)
            deadline = task_record.task.contract.deadline
            if deadline is not None:
                renewed_expires_at = min(renewed_expires_at, deadline)
                if renewed_expires_at <= now:
                    raise TaskDeadlineExceeded("Task deadline leaves no lease renewal window")
                if required_until is not None and renewed_expires_at < required_until:
                    raise ValueError(
                        "renewed Task lease would expire before required_until"
                    )
            try:
                unit_of_work.validate_task_lease(
                    task_record.task, lease_id, fencing_token, now=now,
                )
            except ValueError as error:
                if "expired" in str(error):
                    raise TaskLeaseExpired(str(error)) from error
                raise StaleTaskLease(str(error)) from error
            renewed = current.lease.heartbeat(at=now, expires_at=renewed_expires_at)
            return unit_of_work.update_task_lease(
                renewed, expected_version=current.version,
            )

    def validate(
        self,
        lease_id: LeaseId,
        fencing_token: int,
    ) -> TaskLeaseRecord:
        with self.database.transaction() as unit_of_work:
            now = self._now()
            current = unit_of_work.get_task_lease(lease_id)
            if current is None:
                raise StaleTaskLease("Task lease does not exist")
            task_record = unit_of_work.get_task(current.lease.task_id)
            if task_record is None:
                raise TaskLeaseOwnershipError("leased Task no longer exists")
            self._check_task_deadline(task_record.task, now)
            try:
                return unit_of_work.validate_task_lease(
                    task_record.task, lease_id, fencing_token, now=now,
                )
            except ValueError as error:
                if "expired" in str(error):
                    raise TaskLeaseExpired(str(error)) from error
                raise StaleTaskLease(str(error)) from error

    def release(
        self,
        lease_id: LeaseId,
        fencing_token: int,
        *,
        outbox_destinations: tuple[str, ...] = (),
    ) -> TaskLeaseRecord:
        with self.database.transaction() as unit_of_work:
            now = self._now()
            current = unit_of_work.get_task_lease(lease_id)
            if current is None:
                raise StaleTaskLease("Task lease does not exist")
            if current.lease.fencing_token != fencing_token:
                raise StaleTaskLease("Task lease fencing token is stale")
            if current.lease.status is not LeaseStatus.ACTIVE:
                return current
            status = LeaseStatus.EXPIRED if now >= current.lease.expires_at else LeaseStatus.RELEASED
            closed = current.lease.close(status, at=now)
            updated = unit_of_work.update_task_lease(
                closed, expected_version=current.version,
            )
            agent_record = unit_of_work.get_agent(closed.agent_id)
            if agent_record is None:
                raise TaskLeaseOwnershipError("lease Agent no longer exists")
            event = self._event(
                closed, "task.lease_released" if status is LeaseStatus.RELEASED else "task.lease_expired",
                unit_of_work.next_task_event_sequence(closed.task_id),
                workspace_id=agent_record.agent.contract.workspace_id,
                tab_id=agent_record.agent.contract.tab_id,
                conversation_id=agent_record.agent.contract.conversation_id,
            )
            unit_of_work.append_event(event, outbox_destinations=outbox_destinations)
            unit_of_work.revoke_resource_leases_for_task(
                closed.task_id,
                at=now,
                reason="task_lease_expired" if status is LeaseStatus.EXPIRED else "task_lease_released",
                outbox_destinations=outbox_destinations,
            )
            return updated
