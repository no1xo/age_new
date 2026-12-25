"""Read-only recovery planning from durable task, checkpoint, and operation records."""
from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from age_new.domain.ids import CheckpointId, OperationId, TaskId
from age_new.domain.tasks import TaskState

from .checkpoint_store import Checkpoint
from .database import SQLiteDatabase
from .operation_journal import OperationRecord, OperationStatus
from .task_repository import TaskRecord


class RecoveryDisposition(StrEnum):
    TERMINAL = "terminal"
    WAIT_FOR_USER = "wait_for_user"
    WAIT_FOR_EXTERNAL = "wait_for_external"
    REASSIGN_REQUIRED = "reassign_required"
    RESTORE_CHECKPOINT = "restore_checkpoint"
    RESTART_SAFE_BOUNDARY = "restart_safe_boundary"
    RECONCILIATION_REQUIRED = "reconciliation_required"
    MANUAL_INTERVENTION = "manual_intervention"


@dataclass(frozen=True, slots=True)
class RecoveryPlan:
    task_id: TaskId
    task_state: TaskState
    disposition: RecoveryDisposition
    checkpoint_id: CheckpointId | None
    checkpoint_sequence: int | None
    operation_ids: tuple[OperationId, ...]
    unresolved_operation_ids: tuple[OperationId, ...]
    reason: str

    @property
    def may_resume_after_prerequisites(self) -> bool:
        return self.disposition in {
            RecoveryDisposition.RESTORE_CHECKPOINT,
            RecoveryDisposition.RESTART_SAFE_BOUNDARY,
            RecoveryDisposition.REASSIGN_REQUIRED,
        }

    @property
    def requires_adapter_reconciliation(self) -> bool:
        return bool(self.unresolved_operation_ids) or self.disposition in {
            RecoveryDisposition.WAIT_FOR_EXTERNAL,
            RecoveryDisposition.RECONCILIATION_REQUIRED,
        }


class RecoveryPlanner:
    """Produces a conservative plan; it never executes or retries external actions."""

    def inspect(self, database: SQLiteDatabase, task_id: TaskId) -> RecoveryPlan:
        with database.transaction() as unit_of_work:
            task_record = unit_of_work.get_task(task_id)
            if task_record is None:
                raise KeyError("task does not exist")
            checkpoint = unit_of_work.latest_checkpoint(task_id)
            operations = unit_of_work.list_task_operations(task_id)
        return self.plan(task_record, checkpoint, operations)

    @staticmethod
    def plan(
        task_record: TaskRecord,
        checkpoint: Checkpoint | None,
        operations: tuple[OperationRecord, ...],
    ) -> RecoveryPlan:
        if not isinstance(task_record, TaskRecord):
            raise TypeError("task_record must be TaskRecord")
        task = task_record.task
        if checkpoint is not None and checkpoint.task_id != task.contract.task_id:
            raise ValueError("checkpoint belongs to a different task")
        if any(item.task_id != task.contract.task_id for item in operations):
            raise ValueError("operation history contains a different task_id")
        operation_ids = tuple(item.operation_id for item in operations)
        unresolved = tuple(
            item.operation_id
            for item in operations
            if item.status in {OperationStatus.PREPARED, OperationStatus.OUTCOME_UNKNOWN}
        )
        checkpoint_id = checkpoint.checkpoint_id if checkpoint else None
        checkpoint_sequence = checkpoint.sequence if checkpoint else None

        def build(disposition: RecoveryDisposition, reason: str) -> RecoveryPlan:
            return RecoveryPlan(
                task_id=task.contract.task_id,
                task_state=task.state,
                disposition=disposition,
                checkpoint_id=checkpoint_id,
                checkpoint_sequence=checkpoint_sequence,
                operation_ids=operation_ids,
                unresolved_operation_ids=unresolved,
                reason=reason,
            )

        terminal = task.state in {
            TaskState.SUCCEEDED,
            TaskState.FAILED,
            TaskState.CANCELLED,
            TaskState.TIMED_OUT,
        }
        if unresolved:
            if terminal:
                return build(
                    RecoveryDisposition.MANUAL_INTERVENTION,
                    "terminal task has unresolved side effects; reconcile externally without reopening the task",
                )
            return build(
                RecoveryDisposition.RECONCILIATION_REQUIRED,
                "prepared or outcome_unknown operations must be reconciled before any resume",
            )
        if terminal:
            return build(RecoveryDisposition.TERMINAL, "terminal tasks are never reopened")

        if task.state is TaskState.WAITING_USER:
            return build(RecoveryDisposition.WAIT_FOR_USER, "task is waiting for explicit user input")
        if task.state is TaskState.WAITING_EXTERNAL:
            return build(
                RecoveryDisposition.WAIT_FOR_EXTERNAL,
                "external execution state must be inspected by its adapter before resuming",
            )
        if task.state is TaskState.BLOCKED:
            return build(
                RecoveryDisposition.MANUAL_INTERVENTION,
                "blocked task requires its blocking condition to be resolved",
            )
        if task.state is TaskState.ASSIGNED:
            if operations and checkpoint is None:
                return build(
                    RecoveryDisposition.MANUAL_INTERVENTION,
                    "assigned task has operation history but no checkpoint; worker reassignment could repeat side effects",
                )
            if checkpoint is not None:
                if checkpoint.event_sequence is None or any(
                    item.last_event_sequence is None for item in operations
                ):
                    return build(
                        RecoveryDisposition.MANUAL_INTERVENTION,
                        "checkpoint or operation lacks causal event sequence; ordering cannot be proven safely",
                    )
                operations_after_checkpoint = tuple(
                    item for item in operations
                    if item.last_event_sequence > checkpoint.event_sequence
                )
                if operations_after_checkpoint:
                    return build(
                        RecoveryDisposition.MANUAL_INTERVENTION,
                        "assigned task has operation records at or after its checkpoint",
                    )
                return build(
                    RecoveryDisposition.RESTORE_CHECKPOINT,
                    "restore the latest checkpoint before reassigning the worker",
                )
            return build(
                RecoveryDisposition.REASSIGN_REQUIRED,
                "assigned worker ownership must be checked and safely reassigned",
            )

        if checkpoint is not None:
            if checkpoint.event_sequence is None or any(
                item.last_event_sequence is None for item in operations
            ):
                return build(
                    RecoveryDisposition.MANUAL_INTERVENTION,
                    "checkpoint or operation lacks causal event sequence; ordering cannot be proven safely",
                )
            operations_after_checkpoint = tuple(
                item for item in operations
                if item.last_event_sequence > checkpoint.event_sequence
            )
            if operations_after_checkpoint:
                return build(
                    RecoveryDisposition.MANUAL_INTERVENTION,
                    "operation records exist at or after the checkpoint; progress cannot be inferred safely",
                )
            return build(
                RecoveryDisposition.RESTORE_CHECKPOINT,
                "latest verified checkpoint is available and no later operation is recorded",
            )

        if operations:
            return build(
                RecoveryDisposition.MANUAL_INTERVENTION,
                "operation history exists without a checkpoint; restarting could repeat side effects",
            )

        return build(
            RecoveryDisposition.RESTART_SAFE_BOUNDARY,
            "no checkpoint or side-effect operation exists; restart from the task's durable boundary",
        )
