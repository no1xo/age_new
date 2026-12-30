"""Versioned durable Task records; mutations are coordinated by the unit of work."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import json
import sqlite3
from typing import Any

from age_new.domain.ids import (
    AgentId,
    AttemptId,
    ExecutionSessionId,
    TaskId,
    WorkflowId,
    WorkspaceId,
)
from age_new.domain.tasks import (
    ALLOWED_TRANSITIONS,
    AcceptanceCriterion,
    CriterionVerification,
    Task,
    TaskContract,
    TaskPriority,
    TaskState,
    VerificationStatus,
)


class ConcurrencyConflict(RuntimeError):
    """The stored task version differs from the caller's expected version."""


@dataclass(frozen=True, slots=True)
class TaskRecord:
    task: Task
    version: int


class TaskRepository:
    """Internal repository; public writes are exposed through SQLiteUnitOfWork."""

    @staticmethod
    def _require_transaction(connection: sqlite3.Connection) -> None:
        if not connection.in_transaction:
            raise RuntimeError("task writes require an active unit-of-work transaction")

    @staticmethod
    def _optional_id(identifier_type, value: str | None):
        return identifier_type(value) if value is not None else None

    @staticmethod
    def _serialize_contract(contract: TaskContract) -> str:
        payload = {
            "goal": contract.goal,
            "scope": contract.scope,
            "acceptance_criteria": [
                {
                    "criterion_id": item.criterion_id,
                    "description": item.description,
                    "expected_evidence": list(item.expected_evidence),
                    "mandatory": item.mandatory,
                }
                for item in contract.acceptance_criteria
            ],
            "non_goals": list(contract.non_goals),
            "permissions": list(contract.permissions),
            "deadline": contract.deadline.isoformat() if contract.deadline else None,
            "resource_budget": dict(contract.resource_budget),
            "required_capabilities": list(contract.required_capabilities),
            "priority": contract.priority.value,
            "created_by_principal_id": contract.created_by_principal_id,
        }
        return json.dumps(payload, ensure_ascii=False, allow_nan=False, sort_keys=True)

    @staticmethod
    def _serialize_dependencies(task: Task) -> str:
        return json.dumps([str(item) for item in task.dependencies], separators=(",", ":"))

    @staticmethod
    def _serialize_verifications(task: Task) -> str:
        payload = [
            {
                "criterion_id": item.criterion_id,
                "status": item.status.value,
                "evidence_refs": list(item.evidence_refs),
                "verifier_id": item.verifier_id,
                "checked_at": item.checked_at.isoformat() if item.checked_at else None,
                "reason": item.reason,
            }
            for item in task.verifications
        ]
        return json.dumps(payload, ensure_ascii=False, allow_nan=False, sort_keys=True)

    @classmethod
    def _values(cls, task: Task) -> tuple[Any, ...]:
        return (
            str(task.contract.task_id),
            str(task.contract.workspace_id),
            task.state.value,
            str(task.workflow_id) if task.workflow_id else None,
            str(task.parent_task_id) if task.parent_task_id else None,
            str(task.assigned_agent_id) if task.assigned_agent_id else None,
            str(task.attempt_id) if task.attempt_id else None,
            str(task.execution_session_id) if task.execution_session_id else None,
            task.checkpoint_ref,
            cls._serialize_contract(task.contract),
            cls._serialize_dependencies(task),
            cls._serialize_verifications(task),
            int(task.side_effects_reconciled),
            task.created_at.isoformat(),
            task.updated_at.isoformat(),
        )

    def create(self, connection: sqlite3.Connection, task: Task) -> TaskRecord:
        self._require_transaction(connection)
        if not isinstance(task, Task):
            raise TypeError("task must be Task")
        if task.state is not TaskState.CREATED:
            raise ValueError("new durable tasks must start in Created state")
        connection.execute(
            """
            INSERT INTO tasks (
                task_id, workspace_id, state, workflow_id, parent_task_id,
                assigned_agent_id, attempt_id, execution_session_id, checkpoint_ref,
                contract_json, dependencies_json, verifications_json,
                side_effects_reconciled, created_at, updated_at, version
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
            """,
            self._values(task),
        )
        return TaskRecord(task=task, version=1)

    def update(
        self,
        connection: sqlite3.Connection,
        task: Task,
        *,
        expected_version: int,
    ) -> TaskRecord:
        self._require_transaction(connection)
        if not isinstance(task, Task):
            raise TypeError("task must be Task")
        if isinstance(expected_version, bool) or not isinstance(expected_version, int) or expected_version < 1:
            raise ValueError("expected_version must be a positive integer")

        current = self.get(connection, task.contract.task_id)
        if current is None:
            raise KeyError("task does not exist")
        if current.version != expected_version:
            raise ConcurrencyConflict(
                f"task version conflict: expected {expected_version}, found {current.version}"
            )
        if current.task.state in {
            TaskState.SUCCEEDED,
            TaskState.FAILED,
            TaskState.CANCELLED,
            TaskState.TIMED_OUT,
        }:
            raise ValueError("terminal task records are immutable")
        if task.updated_at < current.task.updated_at:
            raise ValueError("task updated_at cannot move backwards")
        if (
            current.task.contract != task.contract
            or current.task.workflow_id != task.workflow_id
            or current.task.parent_task_id != task.parent_task_id
            or current.task.dependencies != task.dependencies
            or current.task.created_at != task.created_at
        ):
            raise ValueError("task contract, workflow lineage, dependencies, and creation time are immutable")
        if task.state != current.task.state and task.state not in ALLOWED_TRANSITIONS[current.task.state]:
            raise ValueError(
                f"invalid persisted task transition: {current.task.state.value} -> {task.state.value}"
            )

        values = self._values(task)
        cursor = connection.execute(
            """
            UPDATE tasks SET
                workspace_id = ?, state = ?, workflow_id = ?, parent_task_id = ?,
                assigned_agent_id = ?, attempt_id = ?, execution_session_id = ?,
                checkpoint_ref = ?, contract_json = ?, dependencies_json = ?,
                verifications_json = ?, side_effects_reconciled = ?,
                created_at = ?, updated_at = ?, version = version + 1
            WHERE task_id = ? AND version = ?
            """,
            (*values[1:], values[0], expected_version),
        )
        if cursor.rowcount != 1:
            raise ConcurrencyConflict("task changed during update")
        return TaskRecord(task=task, version=expected_version + 1)

    def list_for_workflow(
        self,
        connection: sqlite3.Connection,
        workspace_id: WorkspaceId,
        workflow_id: WorkflowId | None,
    ) -> tuple[TaskRecord, ...]:
        if not isinstance(workspace_id, WorkspaceId):
            raise TypeError("workspace_id must be WorkspaceId")
        if workflow_id is not None and not isinstance(workflow_id, WorkflowId):
            raise TypeError("workflow_id must be WorkflowId or None")
        if workflow_id is None:
            rows = connection.execute(
                """
                SELECT task_id FROM tasks
                WHERE workspace_id = ? AND workflow_id IS NULL
                ORDER BY created_at, task_id
                """,
                (str(workspace_id),),
            ).fetchall()
        else:
            rows = connection.execute(
                """
                SELECT task_id FROM tasks
                WHERE workspace_id = ? AND workflow_id = ?
                ORDER BY created_at, task_id
                """,
                (str(workspace_id), str(workflow_id)),
            ).fetchall()
        return tuple(
            record
            for row in rows
            if (record := self.get(connection, TaskId(row["task_id"]))) is not None
        )

    def list_for_workspace(
        self,
        connection: sqlite3.Connection,
        workspace_id: WorkspaceId,
    ) -> tuple[TaskRecord, ...]:
        if not isinstance(workspace_id, WorkspaceId):
            raise TypeError("workspace_id must be WorkspaceId")
        rows = connection.execute(
            """
            SELECT task_id FROM tasks
            WHERE workspace_id = ?
            ORDER BY created_at, task_id
            """,
            (str(workspace_id),),
        ).fetchall()
        return tuple(
            record
            for row in rows
            if (record := self.get(connection, TaskId(row["task_id"]))) is not None
        )

    def get(
        self, connection: sqlite3.Connection, task_id: TaskId
    ) -> TaskRecord | None:
        if not isinstance(task_id, TaskId):
            raise TypeError("task_id must be TaskId")
        row = connection.execute(
            "SELECT * FROM tasks WHERE task_id = ?", (str(task_id),)
        ).fetchone()
        if row is None:
            return None

        contract_data = json.loads(row["contract_json"])
        contract = TaskContract(
            task_id=TaskId(row["task_id"]),
            workspace_id=WorkspaceId(row["workspace_id"]),
            goal=contract_data["goal"],
            scope=contract_data["scope"],
            acceptance_criteria=tuple(
                AcceptanceCriterion(
                    criterion_id=item["criterion_id"],
                    description=item["description"],
                    expected_evidence=tuple(item["expected_evidence"]),
                    mandatory=item["mandatory"],
                )
                for item in contract_data["acceptance_criteria"]
            ),
            non_goals=tuple(contract_data["non_goals"]),
            permissions=tuple(contract_data["permissions"]),
            deadline=(
                datetime.fromisoformat(contract_data["deadline"])
                if contract_data["deadline"]
                else None
            ),
            resource_budget=contract_data["resource_budget"],
            required_capabilities=tuple(contract_data.get("required_capabilities", ())),
            priority=TaskPriority(contract_data.get("priority", TaskPriority.NORMAL.value)),
            created_by_principal_id=contract_data.get("created_by_principal_id"),
        )
        verifications = tuple(
            CriterionVerification(
                criterion_id=item["criterion_id"],
                status=VerificationStatus(item["status"]),
                evidence_refs=tuple(item["evidence_refs"]),
                verifier_id=item["verifier_id"],
                checked_at=(
                    datetime.fromisoformat(item["checked_at"])
                    if item["checked_at"]
                    else None
                ),
                reason=item["reason"],
            )
            for item in json.loads(row["verifications_json"])
        )
        task = Task(
            contract=contract,
            state=TaskState(row["state"]),
            workflow_id=self._optional_id(WorkflowId, row["workflow_id"]),
            parent_task_id=self._optional_id(TaskId, row["parent_task_id"]),
            dependencies=tuple(TaskId(value) for value in json.loads(row["dependencies_json"])),
            assigned_agent_id=self._optional_id(AgentId, row["assigned_agent_id"]),
            attempt_id=self._optional_id(AttemptId, row["attempt_id"]),
            execution_session_id=self._optional_id(
                ExecutionSessionId, row["execution_session_id"]
            ),
            checkpoint_ref=row["checkpoint_ref"],
            verifications=verifications,
            side_effects_reconciled=bool(row["side_effects_reconciled"]),
            created_at=datetime.fromisoformat(row["created_at"]),
            updated_at=datetime.fromisoformat(row["updated_at"]),
        )
        return TaskRecord(task=task, version=row["version"])
