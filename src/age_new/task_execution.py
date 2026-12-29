"""Explicit Task execution lifecycle over the canonical durable runtime contracts."""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from threading import Lock
from typing import Callable

from age_new.context_compiler import ContextCompilationRequest, TokenCounter

from age_new.domain.events import DomainEvent
from age_new.domain.ids import LeaseId, TaskId
from age_new.domain.tasks import CriterionVerification, TaskState
from age_new.persistence.database import SQLiteDatabase
from age_new.persistence.operation_journal import OperationStatus
from age_new.task_leases import TaskLeaseManager
from age_new.task_cancellation import TaskCancellationRegistry, TaskCancellationToken
from age_new.task_supervisor import TaskSupervisorTransport
from age_new.tool_executor import (
    ToolExecutionContext,
    ToolExecutionResult,
    ToolExecutor,
)
from age_new.model_registry import InferenceDispatcher, InferenceRequest, ToolCallProposal
from age_new.native_tool_calls import NativeToolCallCoordinator, NativeToolCallRunResult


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
        cancellation_registry: TaskCancellationRegistry | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        if task_lease_manager.database is not database:
            raise ValueError("Task lease manager and execution service must share one database")
        if not callable(getattr(tool_executor, "execute", None)):
            raise TypeError("tool_executor must provide execute()")
        if not callable(clock):
            raise TypeError("clock must be callable")
        if cancellation_registry is not None and not isinstance(cancellation_registry, TaskCancellationRegistry):
            raise TypeError("cancellation_registry must be TaskCancellationRegistry or None")
        self.database = database
        self.task_lease_manager = task_lease_manager
        self.tool_executor = tool_executor
        self.cancellation_registry = cancellation_registry or TaskCancellationRegistry()
        self.clock = clock
        self._model_turn_lock = Lock()
        self._active_model_turns: set[TaskId] = set()

    def _claim_model_turn(self, task_id: TaskId) -> None:
        with self._model_turn_lock:
            if task_id in self._active_model_turns:
                raise TaskExecutionNotAdmissible(
                    "Task already has an active model turn"
                )
            self._active_model_turns.add(task_id)

    def _release_model_turn(self, task_id: TaskId) -> None:
        with self._model_turn_lock:
            self._active_model_turns.discard(task_id)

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
        with self.database.transaction() as unit:
            now = self._now()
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
                outbox_destinations=(TaskSupervisorTransport.DESTINATION,),
            )

    def run_model_turn(
        self,
        task_id: TaskId,
        lease_id: LeaseId,
        fencing_token: int,
        coordinator: NativeToolCallCoordinator,
        dispatcher: InferenceDispatcher,
        request: InferenceRequest,
        compilation_request: ContextCompilationRequest,
        token_counter: TokenCounter,
        context_resolver: Callable[[object], ToolExecutionContext],
        *,
        request_ref_factory: Callable[[str, int], str] | None = None,
    ) -> NativeToolCallRunResult:
        """Run bounded model/tool rounds for this RUNNING Task through this service."""
        if not isinstance(coordinator, NativeToolCallCoordinator):
            raise TypeError("coordinator must be NativeToolCallCoordinator")
        if coordinator.executor is not self.tool_executor:
            raise ValueError("coordinator and Task execution service must share one ToolExecutor")
        if not isinstance(dispatcher, InferenceDispatcher):
            raise TypeError("dispatcher must be InferenceDispatcher")
        if not isinstance(request, InferenceRequest):
            raise TypeError("request must be InferenceRequest")
        if not callable(context_resolver):
            raise TypeError("context_resolver must be callable")
        # One Task may have only one active model/tool loop. Without this
        # guard, concurrent calls share the registry token and the first caller
        # to finish can unregister cancellation for the still-running caller.
        self._claim_model_turn(task_id)
        token = None
        try:
            token = self.cancellation_registry.register(
                task_id, linked_token=request.cancellation_token,
            )
            token.raise_if_cancelled()
            bound_request = replace(request, cancellation_token=token)
            execution_binding = self.bind(
                task_id, lease_id, fencing_token, cancellation_token=token,
            )
            return coordinator.run(
                dispatcher,
                bound_request,
                compilation_request,
                token_counter,
                context_resolver,
                request_ref_factory=request_ref_factory,
                execution_binding=execution_binding,
            )
        finally:
            if token is not None:
                self.cancellation_registry.unregister(task_id, token)
            self._release_model_turn(task_id)

    def bind(
        self,
        task_id: TaskId,
        lease_id: LeaseId,
        fencing_token: int,
        *,
        cancellation_token: TaskCancellationToken | None = None,
    ) -> "TaskExecutionBinding":
        """Create a non-generic tool boundary bound to one active Task lease."""
        return TaskExecutionBinding(
            self, task_id, lease_id, fencing_token, cancellation_token,
        )

    def _validate_running_task(
        self,
        task_id: TaskId,
        lease_id: LeaseId,
        fencing_token: int,
    ):
        lease_record = self.task_lease_manager.validate(lease_id, fencing_token)
        if lease_record.lease.task_id != task_id:
            raise TaskExecutionNotAdmissible("execution lease does not belong to this Task")
        with self.database.transaction() as unit:
            current = unit.get_task(task_id)
            if current is None or current.task.state is not TaskState.RUNNING:
                raise TaskExecutionNotAdmissible("tool execution requires a RUNNING Task")
            if (
                current.task.assigned_agent_id != lease_record.lease.agent_id
                or current.task.attempt_id != lease_record.lease.attempt_id
                or current.task.execution_session_id != lease_record.lease.execution_session_id
            ):
                raise TaskExecutionNotAdmissible("execution lease does not own the active Task attempt")
        return lease_record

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
        self._validate_running_task(
            lease_record.lease.task_id,
            context.task_lease_id,
            context.task_fencing_token,
        )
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
        with self.database.transaction() as unit:
            now = self._now()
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


@dataclass(frozen=True, slots=True)
class TaskExecutionBinding:
    """Immutable model-tool delegation bound to one Task lease and ToolExecutor."""

    _service: TaskExecutionService = field(repr=False, compare=False)
    task_id: TaskId
    lease_id: LeaseId
    fencing_token: int
    _cancellation_token: TaskCancellationToken | None = field(
        default=None, repr=False, compare=False,
    )

    def __post_init__(self) -> None:
        if not isinstance(self._service, TaskExecutionService):
            raise TypeError("service must be TaskExecutionService")
        if self._cancellation_token is not None and not isinstance(
            self._cancellation_token, TaskCancellationToken,
        ):
            raise TypeError("cancellation token must be TaskCancellationToken or None")
        self._service._validate_running_task(
            self.task_id, self.lease_id, self.fencing_token,
        )

    @property
    def tool_executor(self) -> ToolExecutor:
        return self._service.tool_executor

    def execute_tool(
        self,
        proposal: ToolCallProposal,
        context: ToolExecutionContext,
        idempotency_key: str,
    ) -> ToolExecutionResult:
        if not isinstance(context, ToolExecutionContext):
            raise TypeError("context must be ToolExecutionContext")
        if (
            context.task_lease_id != self.lease_id
            or context.task_fencing_token != self.fencing_token
        ):
            raise TaskExecutionNotAdmissible(
                "model tool context does not belong to the bound Task lease"
            )
        if self._cancellation_token is not None:
            self._cancellation_token.raise_if_cancelled()
            previous_cancellation_check = context.cancellation_check
            cancellation_token = self._cancellation_token
            context = replace(
                context,
                cancellation_check=lambda: (
                    cancellation_token.is_cancelled
                    or previous_cancellation_check()
                ),
            )
        return self._service.execute_tool(
            proposal, context, idempotency_key=idempotency_key,
        )
