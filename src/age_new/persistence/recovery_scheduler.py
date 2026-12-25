"""Deterministic workflow recovery scheduling over durable Task state."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from enum import StrEnum

from age_new.domain.ids import CheckpointId, TaskId, WorkflowId, WorkspaceId
from age_new.domain.tasks import TaskState
from age_new.persistence.database import SQLiteDatabase
from age_new.persistence.recovery import (
    RecoveryDisposition,
    RecoveryPlan,
    RecoveryPlanner,
)
from age_new.persistence.task_repository import TaskRecord
from age_new.task_graph import TaskGraphResolver, TaskGraphSnapshot


class RecoveryBlocker(StrEnum):
    WAITING_DEPENDENCIES = "waiting_dependencies"
    FAILED_DEPENDENCY = "failed_dependency"
    ACTIVE_LEASE = "active_lease"
    DEADLINE_EXPIRED = "deadline_expired"
    WAITING_USER = "waiting_user"
    WAITING_EXTERNAL = "waiting_external"
    RECONCILIATION_REQUIRED = "reconciliation_required"
    MANUAL_INTERVENTION = "manual_intervention"
    NOT_SCHEDULABLE = "not_schedulable"


@dataclass(frozen=True, slots=True)
class RecoveryCandidate:
    task_id: TaskId
    task_version: int
    disposition: RecoveryDisposition
    checkpoint_id: object | None
    reason: str


@dataclass(frozen=True, slots=True)
class DeferredRecovery:
    task_id: TaskId
    blocker: RecoveryBlocker
    reason: str


@dataclass(frozen=True, slots=True)
class RecoverySchedule:
    workspace_id: WorkspaceId
    workflow_id: WorkflowId | None
    as_of: datetime
    graph: TaskGraphSnapshot
    candidates: tuple[RecoveryCandidate, ...]
    deferred: tuple[DeferredRecovery, ...]
    terminal_task_ids: tuple[TaskId, ...]


class RecoveryScheduler:
    """Builds a read-only, deterministic recovery queue; never executes or polls."""

    _SCHEDULABLE_STATES = frozenset({
        TaskState.READY,
        TaskState.ASSIGNED,
        TaskState.RUNNING,
        TaskState.CHECKPOINTING,
        TaskState.RECOVERING,
    })

    def __init__(
        self,
        *,
        graph_resolver: TaskGraphResolver | None = None,
        recovery_planner: RecoveryPlanner | None = None,
    ) -> None:
        self.graph_resolver = graph_resolver or TaskGraphResolver()
        self.recovery_planner = recovery_planner or RecoveryPlanner()

    def inspect(
        self,
        database: SQLiteDatabase,
        workspace_id: WorkspaceId,
        workflow_id: WorkflowId | None,
        *,
        as_of: datetime | None = None,
    ) -> RecoverySchedule:
        if not callable(getattr(database, "transaction", None)):
            raise TypeError("database must provide transaction()")
        now = as_of or datetime.now(timezone.utc)
        if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("as_of must be timezone-aware")
        now = now.astimezone(timezone.utc)

        with database.transaction() as unit_of_work:
            records = unit_of_work.list_tasks_for_workflow(workspace_id, workflow_id)
            graph = self.graph_resolver.resolve(
                records, workspace_id=workspace_id, workflow_id=workflow_id,
            )
            by_id = {record.task.contract.task_id: record for record in records}
            plans: dict[TaskId, RecoveryPlan] = {}
            active_leases = {}
            for task_id in graph.topological_order:
                record = by_id[task_id]
                plans[task_id] = self.recovery_planner.plan(
                    record,
                    unit_of_work.latest_checkpoint(task_id),
                    unit_of_work.list_task_operations(task_id),
                )
                active_leases[task_id] = unit_of_work.get_active_task_lease(task_id)

        candidates: list[RecoveryCandidate] = []
        deferred: list[DeferredRecovery] = []
        terminal: list[TaskId] = []
        graph_blocked = set(graph.blocked_task_ids)

        for task_id in graph.topological_order:
            record = by_id[task_id]
            task = record.task
            plan = plans[task_id]
            if plan.disposition is RecoveryDisposition.TERMINAL:
                terminal.append(task_id)
                continue
            if task.state not in self._SCHEDULABLE_STATES:
                blocker = self._blocker_for(plan.disposition)
                deferred.append(DeferredRecovery(task_id, blocker, plan.reason))
                continue
            if task.contract.deadline is not None and now >= task.contract.deadline:
                deferred.append(DeferredRecovery(
                    task_id, RecoveryBlocker.DEADLINE_EXPIRED,
                    "Task deadline has passed; scheduler will not dispatch it",
                ))
                continue
            if task_id in graph_blocked:
                deferred.append(DeferredRecovery(
                    task_id, RecoveryBlocker.FAILED_DEPENDENCY,
                    "one or more dependencies are failed or blocked",
                ))
                continue
            dependencies = tuple(by_id[item].task.state for item in task.dependencies)
            if not all(state is TaskState.SUCCEEDED for state in dependencies):
                deferred.append(DeferredRecovery(
                    task_id, RecoveryBlocker.WAITING_DEPENDENCIES,
                    "all Task dependencies must succeed before recovery scheduling",
                ))
                continue
            lease = active_leases[task_id]
            if lease is not None and now < lease.lease.expires_at:
                deferred.append(DeferredRecovery(
                    task_id, RecoveryBlocker.ACTIVE_LEASE,
                    "an unexpired execution lease still owns this Task",
                ))
                continue
            if not plan.may_resume_after_prerequisites:
                deferred.append(DeferredRecovery(
                    task_id, self._blocker_for(plan.disposition), plan.reason,
                ))
                continue
            candidates.append(RecoveryCandidate(
                task_id=task_id,
                task_version=record.version,
                disposition=plan.disposition,
                checkpoint_id=plan.checkpoint_id,
                reason=plan.reason,
            ))

        return RecoverySchedule(
            workspace_id=workspace_id,
            workflow_id=workflow_id,
            as_of=now,
            graph=graph,
            candidates=tuple(candidates),
            deferred=tuple(deferred),
            terminal_task_ids=tuple(terminal),
        )

    @staticmethod
    def _blocker_for(disposition: RecoveryDisposition) -> RecoveryBlocker:
        return {
            RecoveryDisposition.WAIT_FOR_USER: RecoveryBlocker.WAITING_USER,
            RecoveryDisposition.WAIT_FOR_EXTERNAL: RecoveryBlocker.WAITING_EXTERNAL,
            RecoveryDisposition.RECONCILIATION_REQUIRED: RecoveryBlocker.RECONCILIATION_REQUIRED,
            RecoveryDisposition.MANUAL_INTERVENTION: RecoveryBlocker.MANUAL_INTERVENTION,
        }.get(disposition, RecoveryBlocker.NOT_SCHEDULABLE)
