"""Deterministic, read-only Task DAG validation and readiness resolution."""
from __future__ import annotations

from dataclasses import dataclass
from heapq import heappop, heappush
from typing import TYPE_CHECKING

from age_new.domain.ids import TaskId, WorkflowId, WorkspaceId
from age_new.domain.tasks import TERMINAL_STATES, TaskState
from age_new.persistence.task_repository import TaskRecord

if TYPE_CHECKING:
    from age_new.persistence.database import SQLiteDatabase


class TaskGraphIntegrityError(ValueError):
    """A durable Task dependency graph is incomplete, inconsistent, or cyclic."""


@dataclass(frozen=True, slots=True)
class TaskGraphSnapshot:
    workspace_id: WorkspaceId
    workflow_id: WorkflowId | None
    task_ids: tuple[TaskId, ...]
    topological_order: tuple[TaskId, ...]
    ready_task_ids: tuple[TaskId, ...]
    waiting_task_ids: tuple[TaskId, ...]
    blocked_task_ids: tuple[TaskId, ...]


class TaskGraphResolver:
    """Validates a durable workflow DAG and derives deterministic ready work.

    This resolver is read-only: it never advances Task state, assigns an Agent,
    starts execution, or polls for dependency changes.
    """

    @staticmethod
    def resolve(
        records: tuple[TaskRecord, ...],
        *,
        workspace_id: WorkspaceId,
        workflow_id: WorkflowId | None,
    ) -> TaskGraphSnapshot:
        if not isinstance(workspace_id, WorkspaceId):
            raise TypeError("workspace_id must be WorkspaceId")
        if workflow_id is not None and not isinstance(workflow_id, WorkflowId):
            raise TypeError("workflow_id must be WorkflowId or None")
        records = tuple(records)
        if any(not isinstance(record, TaskRecord) for record in records):
            raise TypeError("records must contain TaskRecord values")

        by_id: dict[TaskId, TaskRecord] = {}
        for record in records:
            task = record.task
            task_id = task.contract.task_id
            if task_id in by_id:
                raise TaskGraphIntegrityError(f"duplicate TaskId in graph: {task_id}")
            if task.contract.workspace_id != workspace_id:
                raise TaskGraphIntegrityError("Task graph crosses workspace boundaries")
            if task.workflow_id != workflow_id:
                raise TaskGraphIntegrityError("Task graph crosses workflow boundaries")
            by_id[task_id] = record

        for task_id, record in by_id.items():
            task = record.task
            for dependency_id in task.dependencies:
                dependency = by_id.get(dependency_id)
                if dependency is None:
                    raise TaskGraphIntegrityError(
                        f"Task {task_id} references missing dependency {dependency_id}"
                    )
                if dependency.task.contract.workspace_id != task.contract.workspace_id:
                    raise TaskGraphIntegrityError("Task dependency crosses workspace boundaries")
                if dependency.task.workflow_id != task.workflow_id:
                    raise TaskGraphIntegrityError("Task dependency crosses workflow boundaries")
            if task.parent_task_id is not None:
                parent = by_id.get(task.parent_task_id)
                if parent is None:
                    raise TaskGraphIntegrityError(
                        f"Task {task_id} references missing parent {task.parent_task_id}"
                    )
                if (
                    parent.task.contract.workspace_id != task.contract.workspace_id
                    or parent.task.workflow_id != task.workflow_id
                ):
                    raise TaskGraphIntegrityError("parent Task crosses workspace or workflow boundaries")

        dependents: dict[TaskId, list[TaskId]] = {task_id: [] for task_id in by_id}
        indegree: dict[TaskId, int] = {}
        for task_id, record in by_id.items():
            indegree[task_id] = len(record.task.dependencies)
            for dependency_id in record.task.dependencies:
                dependents[dependency_id].append(task_id)

        def stable_key(task_id: TaskId):
            task = by_id[task_id].task
            return (task.created_at, str(task_id))

        ready_heap: list[tuple[object, str, TaskId]] = []
        for task_id, degree in indegree.items():
            if degree == 0:
                task = by_id[task_id].task
                heappush(ready_heap, (task.created_at, str(task_id), task_id))

        ordered: list[TaskId] = []
        while ready_heap:
            _, _, task_id = heappop(ready_heap)
            ordered.append(task_id)
            for dependent_id in sorted(dependents[task_id], key=stable_key):
                indegree[dependent_id] -= 1
                if indegree[dependent_id] == 0:
                    task = by_id[dependent_id].task
                    heappush(
                        ready_heap,
                        (task.created_at, str(dependent_id), dependent_id),
                    )

        if len(ordered) != len(by_id):
            cyclic = tuple(sorted(
                (task_id for task_id, degree in indegree.items() if degree > 0),
                key=str,
            ))
            raise TaskGraphIntegrityError(
                "Task dependency cycle detected: " + ", ".join(map(str, cyclic))
            )

        ready_ids: list[TaskId] = []
        waiting_ids: list[TaskId] = []
        blocked_ids: list[TaskId] = []
        for task_id in ordered:
            task = by_id[task_id].task
            if task.state is not TaskState.READY:
                continue
            dependency_states = tuple(
                by_id[dependency_id].task.state
                for dependency_id in task.dependencies
            )
            if any(
                state in TERMINAL_STATES and state is not TaskState.SUCCEEDED
                or state is TaskState.BLOCKED
                for state in dependency_states
            ):
                blocked_ids.append(task_id)
            elif all(state is TaskState.SUCCEEDED for state in dependency_states):
                ready_ids.append(task_id)
            else:
                waiting_ids.append(task_id)

        return TaskGraphSnapshot(
            workspace_id=workspace_id,
            workflow_id=workflow_id,
            task_ids=tuple(sorted(by_id, key=stable_key)),
            topological_order=tuple(ordered),
            ready_task_ids=tuple(ready_ids),
            waiting_task_ids=tuple(waiting_ids),
            blocked_task_ids=tuple(blocked_ids),
        )

    def inspect(
        self,
        database: SQLiteDatabase,
        workspace_id: WorkspaceId,
        workflow_id: WorkflowId | None,
    ) -> TaskGraphSnapshot:
        if not callable(getattr(database, "transaction", None)):
            raise TypeError("database must provide transaction()")
        with database.transaction() as unit_of_work:
            records = unit_of_work.list_tasks_for_workflow(workspace_id, workflow_id)
        return self.resolve(records, workspace_id=workspace_id, workflow_id=workflow_id)
