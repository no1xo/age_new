"""Explicit Task execution lifecycle over the canonical durable runtime contracts."""
from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timezone
from typing import Callable

from age_new.domain.events import DomainEvent
from age_new.domain.ids import LeaseId, TaskId
from age_new.domain.tasks import CriterionVerification, TaskState
from age_new.persistence.database import SQLiteDatabase
from age_new.persistence.operation_journal import OperationStatus
from age_new.task_leases import TaskLeaseManager
from age_new.task_supervisor import TaskSupervisorTransport
from age_new.tool_executor import (
    ToolExecutionContext,
    ToolExecutionResult,
    ToolExecutor,
)
from age_new.model_registry import ToolCallProposal


class TaskExecutionError(RuntimeError):
    """Base explicit Task execution lifecycle error."""


class TaskExecutionNotAdmissible(TaskExecutionError):
    """Task is not in the required lifecycle state or lease scope."""


class TaskExecutionUnreconciledOperations(TaskExecutionError):
    """One or more durable operations still require reconciliation."""


class TaskExecutionService:
    """Starts, invokes tools for, and independently completes one leased Task.

    This is an explicitly invoked synchronous service, not a worker or poller.
    Inference remains owned by NativeToolCallCoordinator; every side effect remains
    owned by ToolExecutor and its PolicyRuntime/resource-fencing boundary.
    """

    def __init__(
        self,
        database: SQLiteDatabase,
        task_lease_manager: TaskLeaseManager,
        tool_executor: ToolExecutor,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        if task_lease_manager.database is not database:
            raise ValueError("Task lease manager and execution service must share one database")
        if not callable(getattr(tool_executor, "execute", None)):
            raise TypeError("tool_executor must provide execute()")
        if not callable(clock):
            raise TypeError("clock must be callable")
        self.database = database
        self.task_lease_manager = task_lease_manager
        self.tool_executor = tool_executor
        self.clock = clock

    def _now(self) -> datetime:
        value = self.clock()
        if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("Task execution clock must return a timezone-aware datetime")
        return value.astimezone(timezone.utc)

    def start(
        self,
        task_id: TaskId,
        lease_id: LeaseId,
        fencing_token: int,
    ):
        """Atomically transition the currently leased ASSIGNED Task to RUNNING."""
        if not isinstance(task_id, TaskId):
            raise TypeError("task_id must be TaskId")
        if not isinstance(lease_id, LeaseId):
            raise TypeError("lease_id must be LeaseId")
        now = self._now()
        with self.database.transaction() as unit:
            current = unit.get_task(task_id)
            if current is None:
                raise TaskExecutionNotAdmissible("Task does not exist")
            lease = unit.validate_task_lease(
                current.task, lease_id, fencing_token, now=now,
            ).lease
            if (
                lease.task_id != task_id
                or current.task.assigned_agent_id != lease.agent_id
                or current.task.attempt_id != lease.attempt_id
                or current.task.execution_session_id != lease.execution_session_id
            ):
                raise TaskExecutionNotAdmissible("execution lease does not own this Task attempt")
            if current.task.state is TaskState.RUNNING:
                return current
            if current.task.state is not TaskState.ASSIGNED:
                raise TaskExecutionNotAdmissible("only an ASSIGNED Task can enter RUNNING")
            running = current.task.transition(TaskState.RUNNING, at=now)
            event = DomainEvent.now(
                event_type="task.state_changed",
                sequence=unit.next_task_event_sequence(task_id),
                payload={"state": running.state.value},
                workspace_id=running.contract.workspace_id,
                task_id=task_id,
                agent_id=lease.agent_id,
                execution_session_id=lease.execution_session_id,
            )
            return unit.update_task(
                running,
                event,
                expected_version=current.version,
                lease_id=lease_id,
                fencing_token=fencing_token,
                lease_now=now,
            )

    def execute_tool(
        self,
        proposal: ToolCallProposal,
        context: ToolExecutionContext,
        *,
        idempotency_key: str,
    ) -> ToolExecutionResult:
        """Delegate one proposal only when its trusted lease owns a RUNNING Task."""
        if not isinstance(context, ToolExecutionContext):
            raise TypeError("context must be ToolExecutionContext")
        lease_record = self.task_lease_manager.validate(
            context.task_lease_id, context.task_fencing_token,
        )
        with self.database.transaction() as unit:
            current = unit.get_task(lease_record.lease.task_id)
            if current is None or current.task.state is not TaskState.RUNNING:
                raise TaskExecutionNotAdmissible("tool execution requires a RUNNING Task")
            if (
                current.task.assigned_agent_id != lease_record.lease.agent_id
                or current.task.attempt_id != lease_record.lease.attempt_id
                or current.task.execution_session_id != lease_record.lease.execution_session_id
            ):
                raise TaskExecutionNotAdmissible("execution lease does not own the active Task attempt")
        return self.tool_executor.execute(
            proposal, context, idempotency_key=idempotency_key,
        )

    def complete(
        self,
        task_id: TaskId,
        lease_id: LeaseId,
        fencing_token: int,
        verifications: Iterable[CriterionVerification],
    ):
        """Commit SUCCEEDED only after mandatory independent verification and reconciliation."""
        if not isinstance(task_id, TaskId):
            raise TypeError("task_id must be TaskId")
        if not isinstance(lease_id, LeaseId):
            raise TypeError("lease_id must be LeaseId")
        supplied = tuple(verifications)
        if any(not isinstance(item, CriterionVerification) for item in supplied):
            raise TypeError("verifications must contain CriterionVerification values")
        now = self._now()
        with self.database.transaction() as unit:
            current = unit.get_task(task_id)
            if current is None:
                raise TaskExecutionNotAdmissible("Task does not exist")
            lease = unit.validate_task_lease(
                current.task, lease_id, fencing_token, now=now,
            ).lease
            if current.task.state is not TaskState.RUNNING:
                raise TaskExecutionNotAdmissible("only a RUNNING Task can be completed")
            if (
                lease.task_id != task_id
                or current.task.assigned_agent_id != lease.agent_id
                or current.task.attempt_id != lease.attempt_id
                or current.task.execution_session_id != lease.execution_session_id
            ):
                raise TaskExecutionNotAdmissible("execution lease does not own this Task attempt")

            unresolved = tuple(
                operation for operation in unit.list_task_operations(task_id)
                if operation.status in {
                    OperationStatus.PREPARED,
                    OperationStatus.OUTCOME_UNKNOWN,
                }
            )
            if unresolved:
                raise TaskExecutionUnreconciledOperations(
                    "Task has durable operations that require reconciliation before completion"
                )

            updated = current.task
            for verification in supplied:
                updated = updated.with_verification(verification)
            if updated.verification_status.value != "passed":
                raise TaskExecutionNotAdmissible(
                    "all mandatory acceptance criteria require independent passed verification"
                )
            completed = updated.reconcile_side_effects().transition(
                TaskState.SUCCEEDED, at=now,
            )
            event = DomainEvent.now(
                event_type="task.state_changed",
                sequence=unit.next_task_event_sequence(task_id),
                payload={
                    "state": completed.state.value,
                    "verification_status": completed.verification_status.value,
                    "side_effects_reconciled": completed.side_effects_reconciled,
                },
                workspace_id=completed.contract.workspace_id,
                task_id=task_id,
                agent_id=lease.agent_id,
                execution_session_id=lease.execution_session_id,
            )
            return unit.update_task(
                completed,
                event,
                expected_version=current.version,
                lease_id=lease_id,
                fencing_token=fencing_token,
                lease_now=now,
                outbox_destinations=(TaskSupervisorTransport.DESTINATION,),
            )
