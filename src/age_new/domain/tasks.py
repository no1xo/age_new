"""Task contracts, lifecycle transition rules, and criterion-level verification."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from enum import StrEnum
from math import isfinite
from types import MappingProxyType

from .ids import (
    AgentId,
    AttemptId,
    ExecutionSessionId,
    TaskId,
    WorkflowId,
    WorkspaceId,
)


class TaskState(StrEnum):
    CREATED = "Created"
    PLANNED = "Planned"
    READY = "Ready"
    QUEUED = "Queued"
    ASSIGNED = "Assigned"
    RUNNING = "Running"
    WAITING_EXTERNAL = "WaitingExternal"
    WAITING_USER = "WaitingUser"
    BLOCKED = "Blocked"
    CHECKPOINTING = "Checkpointing"
    RECOVERING = "Recovering"
    SUCCEEDED = "Succeeded"
    FAILED = "Failed"
    CANCELLED = "Cancelled"
    TIMED_OUT = "TimedOut"


class TaskPriority(StrEnum):
    """Durable scheduling priority; it never grants execution authority."""

    CRITICAL = "critical"
    HIGH = "high"
    NORMAL = "normal"
    BACKGROUND = "background"


class VerificationStatus(StrEnum):
    NOT_STARTED = "not_started"
    PENDING = "pending"
    PASSED = "passed"
    FAILED = "failed"
    INCONCLUSIVE = "inconclusive"
    NOT_RUN = "not_run"


TERMINAL_STATES = frozenset(
    {TaskState.SUCCEEDED, TaskState.FAILED, TaskState.CANCELLED, TaskState.TIMED_OUT}
)

ALLOWED_TRANSITIONS: dict[TaskState, frozenset[TaskState]] = {
    TaskState.CREATED: frozenset({TaskState.PLANNED, TaskState.CANCELLED}),
    TaskState.PLANNED: frozenset(
        {TaskState.READY, TaskState.BLOCKED, TaskState.CANCELLED}
    ),
    TaskState.READY: frozenset(
        {TaskState.QUEUED, TaskState.BLOCKED, TaskState.CANCELLED, TaskState.TIMED_OUT}
    ),
    TaskState.QUEUED: frozenset(
        {TaskState.ASSIGNED, TaskState.BLOCKED, TaskState.CANCELLED, TaskState.TIMED_OUT}
    ),
    TaskState.ASSIGNED: frozenset(
        {
            TaskState.RUNNING,
            TaskState.RECOVERING,
            TaskState.QUEUED,
            TaskState.BLOCKED,
            TaskState.CANCELLED,
            TaskState.TIMED_OUT,
        }
    ),
    TaskState.RUNNING: frozenset(
        {
            TaskState.WAITING_EXTERNAL,
            TaskState.WAITING_USER,
            TaskState.BLOCKED,
            TaskState.CHECKPOINTING,
            TaskState.RECOVERING,
            TaskState.SUCCEEDED,
            TaskState.FAILED,
            TaskState.CANCELLED,
            TaskState.TIMED_OUT,
        }
    ),
    TaskState.WAITING_EXTERNAL: frozenset(
        {TaskState.READY, TaskState.RUNNING, TaskState.BLOCKED, TaskState.CANCELLED, TaskState.TIMED_OUT}
    ),
    TaskState.WAITING_USER: frozenset(
        {TaskState.READY, TaskState.RUNNING, TaskState.BLOCKED, TaskState.CANCELLED, TaskState.TIMED_OUT}
    ),
    TaskState.BLOCKED: frozenset(
        {TaskState.READY, TaskState.FAILED, TaskState.CANCELLED, TaskState.TIMED_OUT}
    ),
    TaskState.CHECKPOINTING: frozenset(
        {TaskState.RUNNING, TaskState.RECOVERING, TaskState.FAILED, TaskState.CANCELLED, TaskState.TIMED_OUT}
    ),
    TaskState.RECOVERING: frozenset(
        {TaskState.READY, TaskState.RUNNING, TaskState.BLOCKED, TaskState.FAILED, TaskState.CANCELLED, TaskState.TIMED_OUT}
    ),
    TaskState.SUCCEEDED: frozenset(),
    TaskState.FAILED: frozenset(),
    TaskState.CANCELLED: frozenset(),
    TaskState.TIMED_OUT: frozenset(),
}


def _require_aware(value: datetime | None, name: str) -> None:
    if value is not None and (value.tzinfo is None or value.utcoffset() is None):
        raise ValueError(f"{name} must be timezone-aware")


@dataclass(frozen=True, slots=True)
class AcceptanceCriterion:
    criterion_id: str
    description: str
    expected_evidence: tuple[str, ...]
    mandatory: bool = True

    def __post_init__(self) -> None:
        object.__setattr__(self, "expected_evidence", tuple(self.expected_evidence))
        if not isinstance(self.criterion_id, str) or not self.criterion_id.strip():
            raise ValueError("criterion_id must be non-empty")
        if not isinstance(self.description, str) or not self.description.strip():
            raise ValueError("description must be non-empty")
        if not isinstance(self.mandatory, bool):
            raise TypeError("mandatory must be bool")
        if not self.expected_evidence or any(
            not isinstance(item, str) or not item.strip()
            for item in self.expected_evidence
        ):
            raise ValueError("each criterion must define non-empty expected evidence")


@dataclass(frozen=True, slots=True)
class TaskContract:
    task_id: TaskId
    workspace_id: WorkspaceId
    goal: str
    scope: str
    acceptance_criteria: tuple[AcceptanceCriterion, ...]
    non_goals: tuple[str, ...] = ()
    permissions: tuple[str, ...] = ()
    deadline: datetime | None = None
    resource_budget: Mapping[str, int | float] = field(default_factory=dict)
    required_capabilities: tuple[str, ...] = ()
    priority: TaskPriority = TaskPriority.NORMAL
    # Immutable identity reference from the trusted authentication boundary.
    # None is retained only for legacy/system-created records and cannot be admitted.
    created_by_principal_id: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "acceptance_criteria", tuple(self.acceptance_criteria))
        object.__setattr__(self, "non_goals", tuple(self.non_goals))
        object.__setattr__(self, "permissions", tuple(self.permissions))
        object.__setattr__(self, "required_capabilities", tuple(self.required_capabilities))
        if any(
            not isinstance(item, AcceptanceCriterion)
            for item in self.acceptance_criteria
        ):
            raise TypeError("acceptance_criteria must contain AcceptanceCriterion values")
        if not isinstance(self.task_id, TaskId) or not isinstance(
            self.workspace_id, WorkspaceId
        ):
            raise TypeError(
                "task_id and workspace_id require dedicated identifier types"
            )
        if (
            not isinstance(self.goal, str)
            or not self.goal.strip()
            or not isinstance(self.scope, str)
            or not self.scope.strip()
        ):
            raise ValueError("goal and scope must be non-empty strings")
        if any(
            not isinstance(item, str) or not item.strip()
            for item in (*self.non_goals, *self.permissions, *self.required_capabilities)
        ):
            raise ValueError("non_goals, permissions, and required_capabilities must contain non-empty strings")
        if len(self.required_capabilities) != len(set(self.required_capabilities)):
            raise ValueError("required_capabilities must be unique")
        if not isinstance(self.priority, TaskPriority):
            raise TypeError("priority must be TaskPriority")
        if self.created_by_principal_id is not None and (
            not isinstance(self.created_by_principal_id, str)
            or not self.created_by_principal_id.strip()
        ):
            raise ValueError("created_by_principal_id must be a non-empty string or None")
        if not self.acceptance_criteria:
            raise ValueError("at least one acceptance criterion is required")
        criterion_ids = [item.criterion_id for item in self.acceptance_criteria]
        if len(criterion_ids) != len(set(criterion_ids)):
            raise ValueError("criterion_id values must be unique within a task")
        if not any(item.mandatory for item in self.acceptance_criteria):
            raise ValueError("at least one mandatory criterion is required")

        _require_aware(self.deadline, "deadline")
        if self.deadline is not None:
            object.__setattr__(
                self, "deadline", self.deadline.astimezone(timezone.utc)
            )

        budget = dict(self.resource_budget)
        for name, amount in budget.items():
            if not isinstance(name, str) or not name.strip():
                raise ValueError("resource budget names must be non-empty")
            if (
                isinstance(amount, bool)
                or not isinstance(amount, (int, float))
                or amount < 0
            ):
                raise ValueError(f"resource budget '{name}' must be non-negative")
            if isinstance(amount, float) and not isfinite(amount):
                raise ValueError(f"resource budget '{name}' must be finite")
        object.__setattr__(self, "resource_budget", MappingProxyType(budget))


@dataclass(frozen=True, slots=True)
class TaskAdmissionEvidence:
    """Version-bound references proving separate policy and resource admission."""

    task_id: TaskId
    workspace_id: WorkspaceId
    task_version: int
    policy_decision_ref: str
    resource_reservation_ref: str
    evaluated_at: datetime
    expires_at: datetime

    def __post_init__(self) -> None:
        if not isinstance(self.task_id, TaskId) or not isinstance(self.workspace_id, WorkspaceId):
            raise TypeError("admission evidence requires typed TaskId and WorkspaceId")
        if isinstance(self.task_version, bool) or not isinstance(self.task_version, int) or self.task_version < 1:
            raise ValueError("task_version must be a positive integer")
        for name in ("policy_decision_ref", "resource_reservation_ref"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} must be non-empty")
        if not isinstance(self.evaluated_at, datetime) or not isinstance(self.expires_at, datetime):
            raise TypeError("evaluated_at and expires_at must be datetime values")
        _require_aware(self.evaluated_at, "evaluated_at")
        _require_aware(self.expires_at, "expires_at")
        object.__setattr__(self, "evaluated_at", self.evaluated_at.astimezone(timezone.utc))
        object.__setattr__(self, "expires_at", self.expires_at.astimezone(timezone.utc))
        if self.expires_at <= self.evaluated_at:
            raise ValueError("admission evidence must expire after evaluation")


@dataclass(frozen=True, slots=True)
class CriterionVerification:
    criterion_id: str
    status: VerificationStatus
    evidence_refs: tuple[str, ...] = ()
    verifier_id: str | None = None
    checked_at: datetime | None = None
    reason: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "evidence_refs", tuple(self.evidence_refs))
        if not isinstance(self.criterion_id, str) or not self.criterion_id.strip():
            raise ValueError("criterion_id must be non-empty")
        if not isinstance(self.status, VerificationStatus):
            raise TypeError("status must be VerificationStatus")
        if any(
            not isinstance(ref, str) or not ref.strip() for ref in self.evidence_refs
        ):
            raise ValueError("evidence_refs must contain non-empty strings")
        if self.verifier_id is not None and not self.verifier_id.strip():
            raise ValueError("verifier_id cannot be blank")

        _require_aware(self.checked_at, "checked_at")
        if self.checked_at is not None:
            object.__setattr__(
                self, "checked_at", self.checked_at.astimezone(timezone.utc)
            )

        if self.status is VerificationStatus.PASSED and (
            not self.evidence_refs or not self.verifier_id or self.checked_at is None
        ):
            raise ValueError(
                "passed verification requires evidence_refs, verifier_id, and checked_at"
            )
        if self.status in {
            VerificationStatus.FAILED,
            VerificationStatus.INCONCLUSIVE,
            VerificationStatus.NOT_RUN,
        } and not (self.reason and self.reason.strip()):
            raise ValueError(f"{self.status.value} verification requires a reason")


@dataclass(frozen=True, slots=True)
class Task:
    contract: TaskContract
    state: TaskState = TaskState.CREATED
    workflow_id: WorkflowId | None = None
    parent_task_id: TaskId | None = None
    dependencies: tuple[TaskId, ...] = ()
    assigned_agent_id: AgentId | None = None
    attempt_id: AttemptId | None = None
    execution_session_id: ExecutionSessionId | None = None
    checkpoint_ref: str | None = None
    verifications: tuple[CriterionVerification, ...] = ()
    side_effects_reconciled: bool = False
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    def __post_init__(self) -> None:
        if not isinstance(self.contract, TaskContract):
            raise TypeError("contract must be TaskContract")
        object.__setattr__(self, "dependencies", tuple(self.dependencies))
        object.__setattr__(self, "verifications", tuple(self.verifications))
        if any(
            not isinstance(item, CriterionVerification) for item in self.verifications
        ):
            raise TypeError("verifications must contain CriterionVerification values")
        if not isinstance(self.state, TaskState):
            raise TypeError("state must be TaskState")

        _require_aware(self.created_at, "created_at")
        _require_aware(self.updated_at, "updated_at")
        object.__setattr__(
            self, "created_at", self.created_at.astimezone(timezone.utc)
        )
        object.__setattr__(
            self, "updated_at", self.updated_at.astimezone(timezone.utc)
        )

        expected_types = {
            "workflow_id": WorkflowId,
            "parent_task_id": TaskId,
            "assigned_agent_id": AgentId,
            "attempt_id": AttemptId,
            "execution_session_id": ExecutionSessionId,
        }
        for name, expected_type in expected_types.items():
            value = getattr(self, name)
            if value is not None and not isinstance(value, expected_type):
                raise TypeError(f"{name} must be {expected_type.__name__}")

        if self.checkpoint_ref is not None and not self.checkpoint_ref.strip():
            raise ValueError("checkpoint_ref cannot be blank")
        if self.contract.task_id == self.parent_task_id:
            raise ValueError("task cannot be its own parent")
        if any(not isinstance(dep, TaskId) for dep in self.dependencies):
            raise TypeError("dependencies must contain TaskId values")

        criterion_ids = {
            item.criterion_id for item in self.contract.acceptance_criteria
        }
        verification_ids = [item.criterion_id for item in self.verifications]
        if len(verification_ids) != len(set(verification_ids)):
            raise ValueError("criterion verification records must be unique")
        if not set(verification_ids).issubset(criterion_ids):
            raise ValueError("verification references unknown criterion")
        if self.assigned_agent_id is not None and any(
            item.status is VerificationStatus.PASSED
            and item.verifier_id == str(self.assigned_agent_id)
            for item in self.verifications
        ):
            raise ValueError(
                "the assigned agent cannot independently verify its own task"
            )
        if len(self.dependencies) != len(set(self.dependencies)):
            raise ValueError("task dependencies must be unique")
        if self.contract.task_id in self.dependencies:
            raise ValueError("task cannot depend on itself")

        if self.state is TaskState.SUCCEEDED:
            if self.verification_status is not VerificationStatus.PASSED:
                raise ValueError(
                    "a succeeded task requires all mandatory criteria to be passed"
                )
            if not self.side_effects_reconciled:
                raise ValueError("a succeeded task requires reconciled side effects")

    @property
    def verification_status(self) -> VerificationStatus:
        mandatory_ids = {
            item.criterion_id
            for item in self.contract.acceptance_criteria
            if item.mandatory
        }
        records = {item.criterion_id: item.status for item in self.verifications}
        statuses = [
            records.get(criterion_id, VerificationStatus.NOT_STARTED)
            for criterion_id in mandatory_ids
        ]
        if all(status is VerificationStatus.PASSED for status in statuses):
            return VerificationStatus.PASSED
        for status in (
            VerificationStatus.FAILED,
            VerificationStatus.PENDING,
            VerificationStatus.INCONCLUSIVE,
            VerificationStatus.NOT_RUN,
        ):
            if status in statuses:
                return status
        return VerificationStatus.NOT_STARTED

    def with_verification(self, verification: CriterionVerification) -> Task:
        if self.state in TERMINAL_STATES:
            raise ValueError("terminal task verification is immutable")
        known_ids = {
            item.criterion_id for item in self.contract.acceptance_criteria
        }
        if verification.criterion_id not in known_ids:
            raise ValueError("verification references unknown criterion")
        if (
            verification.status is VerificationStatus.PASSED
            and self.assigned_agent_id is not None
            and verification.verifier_id == str(self.assigned_agent_id)
        ):
            raise ValueError(
                "the assigned agent cannot independently verify its own task"
            )

        updated = [
            item
            for item in self.verifications
            if item.criterion_id != verification.criterion_id
        ]
        updated.append(verification)
        return replace(
            self,
            verifications=tuple(updated),
            updated_at=datetime.now(timezone.utc),
        )

    def reconcile_side_effects(self) -> Task:
        if self.state in TERMINAL_STATES:
            raise ValueError("terminal task state is immutable")
        return replace(
            self,
            side_effects_reconciled=True,
            updated_at=datetime.now(timezone.utc),
        )

    def transition(
        self, next_state: TaskState, *, at: datetime | None = None
    ) -> Task:
        if not isinstance(next_state, TaskState):
            raise TypeError("next_state must be TaskState")
        if next_state not in ALLOWED_TRANSITIONS[self.state]:
            raise ValueError(
                f"invalid task transition: {self.state.value} -> {next_state.value}"
            )
        if next_state is TaskState.SUCCEEDED:
            if self.verification_status is not VerificationStatus.PASSED:
                raise ValueError(
                    "task cannot succeed until all mandatory criteria are passed"
                )
            if not self.side_effects_reconciled:
                raise ValueError(
                    "task cannot succeed while side effects are unreconciled"
                )

        transition_time = at or datetime.now(timezone.utc)
        _require_aware(transition_time, "transition timestamp")
        return replace(self, state=next_state, updated_at=transition_time)
