"""Explicit safe preparation of expired Task executions for reassignment."""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Callable

from age_new.domain.agents import AgentState
from age_new.domain.events import DomainEvent
from age_new.domain.ids import TaskId
from age_new.domain.leases import LeaseStatus
from age_new.domain.tasks import TaskState
from age_new.persistence.database import SQLiteDatabase
from age_new.persistence.recovery import (
    RecoveryDisposition,
    RecoveryPlan,
    RecoveryPlanner,
)
from age_new.persistence.task_lease_repository import TaskLeaseRecord
from age_new.persistence.task_repository import TaskRecord
from age_new.persistence.supervisor_inbox import SupervisorAction


class TaskRecoveryError(RuntimeError):
    """Base safe Task recovery preparation error."""


class TaskRecoveryBlocked(TaskRecoveryError):
    """Durable state does not prove that automatic reassignment is safe."""


@dataclass(frozen=True, slots=True)
class TaskRecoveryResult:
    task: TaskRecord
    plan: RecoveryPlan
    expired_lease: TaskLeaseRecord


class TaskRecoveryCoordinator:
    """Prepare only side-effect-free, expired executions for a fresh assignment.

    The Supervisor must first consume the durable lease-expiry event and release
    the old Agent. Checkpoint restoration and side-effect reconciliation remain
    explicit adapter responsibilities and are never guessed or retried here.
    """

    _EXECUTION_STATES = frozenset({
        TaskState.ASSIGNED,
        TaskState.RUNNING,
        TaskState.CHECKPOINTING,
        TaskState.RECOVERING,
    })
    _SAFE_DISPOSITIONS = frozenset({
        RecoveryDisposition.REASSIGN_REQUIRED,
        RecoveryDisposition.RESTART_SAFE_BOUNDARY,
    })

    def __init__(
        self,
        database: SQLiteDatabase,
        *,
        clock: Callable[[], datetime] | None = None,
        recovery_planner: RecoveryPlanner | None = None,
    ) -> None:
        if not callable(getattr(database, "transaction", None)):
            raise TypeError("database must provide transaction()")
        if clock is not None and not callable(clock):
            raise TypeError("clock must be callable")
        self.database = database
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.recovery_planner = recovery_planner or RecoveryPlanner()

    def _now(self) -> datetime:
        value = self.clock()
        if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("recovery clock must return a timezone-aware datetime")
        return value.astimezone(timezone.utc)

    def prepare(
        self,
        task_id: TaskId,
        *,
        outbox_destinations: tuple[str, ...] = (),
    ) -> TaskRecoveryResult:
        if not isinstance(task_id, TaskId):
            raise TypeError("task_id must be TaskId")
        if isinstance(outbox_destinations, str) or any(
            not isinstance(item, str) or not item.strip()
            for item in outbox_destinations
        ):
            raise ValueError("outbox_destinations must contain non-empty strings")
        now = self._now()

        with self.database.transaction() as unit_of_work:
            task_record = unit_of_work.get_task(task_id)
            if task_record is None:
                raise KeyError("Task does not exist")
            task = task_record.task
            if task.state not in self._EXECUTION_STATES:
                raise TaskRecoveryBlocked("Task is not in an execution state")
            if task.contract.deadline is not None and now >= task.contract.deadline:
                raise TaskRecoveryBlocked("Task deadline has expired; recovery cannot requeue it")
            if task.assigned_agent_id is None or task.attempt_id is None or task.execution_session_id is None:
                raise TaskRecoveryBlocked("execution Task lacks complete durable ownership identity")

            lease_record = unit_of_work.get_latest_task_lease(task_id)
            if lease_record is None:
                raise TaskRecoveryBlocked("Task has no durable lease history")
            lease = lease_record.lease
            if (
                lease.status is not LeaseStatus.EXPIRED
                or now < lease.expires_at
                or lease.agent_id != task.assigned_agent_id
                or lease.attempt_id != task.attempt_id
                or lease.execution_session_id != task.execution_session_id
            ):
                raise TaskRecoveryBlocked("latest durable lease is not the expired owner of this Task")

            agent_record = unit_of_work.get_agent(task.assigned_agent_id)
            if agent_record is None:
                raise TaskRecoveryBlocked("expired lease Agent no longer exists")
            if agent_record.agent.contract.workspace_id != task.contract.workspace_id:
                raise TaskRecoveryBlocked("expired lease Agent belongs to another workspace")
            if agent_record.agent.state is not AgentState.DORMANT:
                raise TaskRecoveryBlocked(
                    "Supervisor must reconcile and release the expired Agent before recovery"
                )

            expiry_events = unit_of_work.events.list_for_task(
                unit_of_work.connection, task_id,
            )
            expiry_event = next((
                event for event in reversed(expiry_events)
                if event.event_type == "task.lease_expired"
                and event.payload.get("lease_id") == str(lease.lease_id)
                and event.agent_id == lease.agent_id
            ), None)
            if expiry_event is None:
                raise TaskRecoveryBlocked(
                    "durable lease-expiry event for the latest lease is missing"
                )
            supervisor_record = unit_of_work.get_supervisor_decision(
                expiry_event.event_id,
            )
            if supervisor_record is None:
                raise TaskRecoveryBlocked(
                    "Supervisor must consume the durable lease-expiry event before recovery"
                )
            supervisor_decision = supervisor_record.decision

            workflow_records = unit_of_work.list_tasks_for_workflow(
                task.contract.workspace_id, task.workflow_id,
            )
            by_id = {
                record.task.contract.task_id: record
                for record in workflow_records
            }
            for dependency_id in task.dependencies:
                dependency = by_id.get(dependency_id)
                if dependency is None or dependency.task.state is not TaskState.SUCCEEDED:
                    raise TaskRecoveryBlocked(
                        "all Task dependencies must be durably SUCCEEDED before recovery"
                    )

            checkpoint = unit_of_work.latest_checkpoint(task_id)
            if checkpoint is None and task.checkpoint_ref is not None:
                raise TaskRecoveryBlocked(
                    "Task references a checkpoint that is missing from durable checkpoint storage"
                )
            operations = unit_of_work.list_task_operations(task_id)
            plan = self.recovery_planner.plan(task_record, checkpoint, operations)
            if plan.disposition not in self._SAFE_DISPOSITIONS or plan.checkpoint_id is not None:
                raise TaskRecoveryBlocked(
                    f"recovery requires {plan.disposition.value}: {plan.reason}"
                )
            if (
                supervisor_decision.action is not SupervisorAction.RECOVERY_CANDIDATE
                or supervisor_decision.task_id != task_id
                or supervisor_decision.task_state is not task.state
                or supervisor_decision.observed_task_version != task_record.version
            ):
                raise TaskRecoveryBlocked(
                    "Supervisor has not recorded a current recovery-candidate decision"
                )

            current = task_record
            if task.state is not TaskState.RECOVERING:
                recovering = task.transition(TaskState.RECOVERING, at=now)
                recovering_event = DomainEvent.now(
                    event_type="task.recovery_started",
                    sequence=unit_of_work.next_task_event_sequence(task_id),
                    payload={
                        "from_state": task.state.value,
                        "state": recovering.state.value,
                        "lease_id": str(lease.lease_id),
                        "fencing_token": lease.fencing_token,
                    },
                    workspace_id=task.contract.workspace_id,
                    task_id=task_id,
                    agent_id=lease.agent_id,
                    execution_session_id=lease.execution_session_id,
                )
                current = unit_of_work.update_task_after_expired_lease(
                    recovering,
                    recovering_event,
                    expected_version=current.version,
                    lease_id=lease.lease_id,
                    now=now,
                    outbox_destinations=outbox_destinations,
                )

            ready = current.task.transition(TaskState.READY, at=now)
            ready_event = DomainEvent.now(
                event_type="task.state_changed",
                sequence=unit_of_work.next_task_event_sequence(task_id),
                payload={
                    "state": ready.state.value,
                    "reason": "safe_expired_lease_recovery",
                },
                workspace_id=task.contract.workspace_id,
                task_id=task_id,
                agent_id=lease.agent_id,
                execution_session_id=lease.execution_session_id,
            )
            ready_record = unit_of_work.update_task_after_expired_lease(
                ready,
                ready_event,
                expected_version=current.version,
                lease_id=lease.lease_id,
                now=now,
                outbox_destinations=outbox_destinations,
            )

            unassigned = replace(
                ready_record.task,
                assigned_agent_id=None,
                attempt_id=None,
                execution_session_id=None,
                checkpoint_ref=None,
                updated_at=now,
            )
            prepared_event = DomainEvent.now(
                event_type="task.recovery_prepared",
                sequence=unit_of_work.next_task_event_sequence(task_id),
                payload={
                    "state": unassigned.state.value,
                    "previous_agent_id": str(lease.agent_id),
                    "previous_attempt_id": str(lease.attempt_id),
                    "previous_execution_session_id": str(lease.execution_session_id),
                    "recovery_disposition": plan.disposition.value,
                },
                workspace_id=task.contract.workspace_id,
                task_id=task_id,
                agent_id=lease.agent_id,
            )
            prepared_record = unit_of_work.update_task(
                unassigned,
                prepared_event,
                expected_version=ready_record.version,
                outbox_destinations=outbox_destinations,
            )
            return TaskRecoveryResult(
                task=prepared_record,
                plan=plan,
                expired_lease=lease_record,
            )
