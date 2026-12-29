"""Atomic Task-to-Agent assignment with durable ownership and lease creation."""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
import math
from typing import Callable

from age_new.domain.agents import AgentState, AgentTransitionCause
from age_new.domain.events import DomainEvent
from age_new.domain.ids import (
    AgentId, AttemptId, ExecutionSessionId, LeaseId, TaskId,
)
from age_new.domain.leases import LeaseStatus, TaskLease
from age_new.domain.tasks import TERMINAL_STATES, TaskAdmissionEvidence, TaskState
from age_new.persistence.agent_repository import AgentRecord
from age_new.persistence.database import SQLiteDatabase
from age_new.persistence.task_lease_repository import TaskLeaseRecord
from age_new.persistence.task_repository import TaskRecord
from age_new.task_graph import TaskGraphResolver


class TaskAssignmentError(RuntimeError):
    """Base Task assignment failure."""


class TaskNotAdmissible(TaskAssignmentError):
    """Task is not ready or its dependencies are incomplete."""


class AgentUnavailable(TaskAssignmentError):
    """Agent is not dormant, available, or in the Task workspace."""


class TaskAlreadyOwned(TaskAssignmentError):
    """Task or Agent already has active ownership."""


class TaskAssignmentDeadlineExpired(TaskAssignmentError):
    """Task deadline elapsed before assignment."""


@dataclass(frozen=True, slots=True)
class TaskAssignmentResult:
    task: TaskRecord
    agent: AgentRecord
    lease: TaskLeaseRecord


class TaskAssignmentService:
    """Atomically queues, assigns, activates, and fences one ready Task.

    This service does not start a worker or execute the Task. It establishes the
    durable ownership boundary that a later execution adapter must present.
    """

    def __init__(
        self,
        database: SQLiteDatabase,
        *,
        clock: Callable[[], datetime] | None = None,
        max_lease_ttl_seconds: int = 3600,
        graph_resolver: TaskGraphResolver | None = None,
    ) -> None:
        if not callable(getattr(database, "transaction", None)):
            raise TypeError("database must provide transaction()")
        if (
            isinstance(max_lease_ttl_seconds, bool)
            or not isinstance(max_lease_ttl_seconds, int)
            or max_lease_ttl_seconds < 1
        ):
            raise ValueError("max_lease_ttl_seconds must be a positive integer")
        self.database = database
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.max_lease_ttl_seconds = max_lease_ttl_seconds
        self.graph_resolver = graph_resolver or TaskGraphResolver()

    def _now(self) -> datetime:
        value = self.clock()
        if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("Task assignment clock must return a timezone-aware datetime")
        return value.astimezone(timezone.utc)

    def _ttl(self, value: int | float) -> timedelta:
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise ValueError("lease_ttl_seconds must be a finite number")
        if value <= 0 or value > self.max_lease_ttl_seconds:
            raise ValueError("lease_ttl_seconds is outside the permitted range")
        return timedelta(seconds=value)


    def assign_first_compatible_agent(
        self,
        task_id: TaskId,
        *,
        admission_evidence: TaskAdmissionEvidence,
        lease_ttl_seconds: int | float = 60,
        outbox_destinations: tuple[str, ...] = (),
    ) -> TaskAssignmentResult:
        """Select a dormant capability-compatible Agent, then atomically assign.

        Candidate discovery is advisory. Each assignment is revalidated under the
        TaskAssignmentService transaction, so concurrent claims cannot double-own
        either the Task or Agent.
        """
        if not isinstance(task_id, TaskId):
            raise TypeError("task_id must be TaskId")
        if not isinstance(admission_evidence, TaskAdmissionEvidence):
            raise TypeError("admission_evidence must be TaskAdmissionEvidence")
        with self.database.transaction() as unit_of_work:
            task_record = unit_of_work.get_task(task_id)
            if task_record is None:
                raise TaskNotAdmissible("Task does not exist")
            task = task_record.task
            if (
                admission_evidence.task_id != task_id
                or admission_evidence.workspace_id != task.contract.workspace_id
                or admission_evidence.task_version != task_record.version
            ):
                raise TaskNotAdmissible("Task admission evidence is stale or incorrectly scoped")
            rows = unit_of_work.connection.execute(
                """
                SELECT agent_id FROM agents
                WHERE workspace_id = ? AND state = 'dormant'
                ORDER BY is_primary DESC, created_at, agent_id
                """,
                (str(task.contract.workspace_id),),
            ).fetchall()
            candidates = tuple(
                record
                for row in rows
                if (record := unit_of_work.get_agent(AgentId(row["agent_id"]))) is not None
                and set(task.contract.required_capabilities).issubset(
                    record.agent.contract.capability_refs
                )
            )
        if not candidates:
            raise AgentUnavailable("no DORMANT Agent declares all Task required capabilities")
        last_unavailable = None
        for candidate in candidates:
            try:
                return self.assign(
                    task_id,
                    candidate.agent.contract.agent_id,
                    AttemptId.new(),
                    ExecutionSessionId.new(),
                    lease_ttl_seconds=lease_ttl_seconds,
                    outbox_destinations=outbox_destinations,
                    admission_evidence=admission_evidence,
                )
            except AgentUnavailable as error:
                last_unavailable = error
        raise AgentUnavailable(
            "all capability-compatible Agents became unavailable before assignment"
        ) from last_unavailable


    def assign(
        self,
        task_id: TaskId,
        agent_id: AgentId,
        attempt_id: AttemptId,
        execution_session_id: ExecutionSessionId,
        *,
        lease_ttl_seconds: int | float = 60,
        outbox_destinations: tuple[str, ...] = (),
        admission_evidence: TaskAdmissionEvidence | None = None,
    ) -> TaskAssignmentResult:
        for name, value, expected in (
            ("task_id", task_id, TaskId),
            ("agent_id", agent_id, AgentId),
            ("attempt_id", attempt_id, AttemptId),
            ("execution_session_id", execution_session_id, ExecutionSessionId),
        ):
            if not isinstance(value, expected):
                raise TypeError(f"{name} must be {expected.__name__}")
        ttl = self._ttl(lease_ttl_seconds)
        if isinstance(outbox_destinations, str):
            raise TypeError("outbox_destinations must be a sequence of destination strings")

        with self.database.transaction() as unit_of_work:
            # Sample time only after BEGIN IMMEDIATE has acquired the writer lock.
            now = self._now()
            task_record = unit_of_work.get_task(task_id)
            if task_record is None:
                raise TaskNotAdmissible("Task does not exist")
            task = task_record.task
            if admission_evidence is not None:
                if not isinstance(admission_evidence, TaskAdmissionEvidence):
                    raise TypeError("admission_evidence must be TaskAdmissionEvidence or None")
                if (
                    admission_evidence.task_id != task_id
                    or admission_evidence.workspace_id != task.contract.workspace_id
                    or admission_evidence.task_version != task_record.version
                    or now < admission_evidence.evaluated_at
                    or now >= admission_evidence.expires_at
                ):
                    raise TaskNotAdmissible("Task admission evidence is stale or scoped to another Task")
                admission_event = DomainEvent.now(
                    event_type="task.admission_accepted",
                    sequence=unit_of_work.next_task_event_sequence(task_id),
                    payload={
                        "task_version": admission_evidence.task_version,
                        "policy_decision_ref": admission_evidence.policy_decision_ref,
                        "resource_reservation_ref": admission_evidence.resource_reservation_ref,
                        "evaluated_at": admission_evidence.evaluated_at.isoformat(),
                        "expires_at": admission_evidence.expires_at.isoformat(),
                    },
                    workspace_id=task.contract.workspace_id,
                    task_id=task_id,
                )
                unit_of_work.append_event(admission_event)
            if task.contract.deadline is not None and now >= task.contract.deadline:
                raise TaskAssignmentDeadlineExpired("Task deadline has elapsed")

            execution_states = {
                TaskState.ASSIGNED, TaskState.RUNNING,
                TaskState.CHECKPOINTING, TaskState.RECOVERING,
            }
            same_assignment = (
                task.assigned_agent_id == agent_id
                and task.attempt_id == attempt_id
                and task.execution_session_id == execution_session_id
            )
            if task.state in execution_states:
                if not same_assignment:
                    raise TaskAlreadyOwned(
                        "Task is already assigned to a different Agent or execution attempt"
                    )
                agent_record = unit_of_work.get_agent(agent_id)
                if agent_record is None or agent_record.agent.state is not AgentState.ACTIVE:
                    raise AgentUnavailable("existing assignment Agent is not ACTIVE")
                active_lease = unit_of_work.get_active_task_lease(task_id)
                if active_lease is None:
                    raise TaskAlreadyOwned("existing assignment has no active execution lease")
                lease = active_lease.lease
                if (
                    lease.agent_id != agent_id
                    or lease.attempt_id != attempt_id
                    or lease.execution_session_id != execution_session_id
                    or now >= lease.expires_at
                ):
                    raise TaskAlreadyOwned("existing assignment lease is stale or expired")
                validated_lease = unit_of_work.validate_task_lease(
                    task, lease.lease_id, lease.fencing_token, now=now,
                )
                return TaskAssignmentResult(
                    task=task_record,
                    agent=agent_record,
                    lease=validated_lease,
                )
            if task.state is not TaskState.READY:
                if task.assigned_agent_id is not None:
                    raise TaskAlreadyOwned("Task retains a prior Agent assignment")
                raise TaskNotAdmissible("only a READY Task can be assigned")
            if task.attempt_id == attempt_id:
                raise TaskNotAdmissible("each assignment requires a new AttemptId")
            if task.execution_session_id == execution_session_id:
                raise TaskNotAdmissible("each assignment requires a new ExecutionSessionId")
            if task.assigned_agent_id is not None and task.assigned_agent_id != agent_id:
                previous_agent = unit_of_work.get_agent(task.assigned_agent_id)
                if previous_agent is None:
                    raise AgentUnavailable("previous Task Agent no longer exists")
                if previous_agent.agent.state in {AgentState.ACTIVE, AgentState.BLOCKED}:
                    raise AgentUnavailable(
                        "previous Task Agent must be reconciled before reassignment"
                    )

            workflow_records = unit_of_work.list_tasks_for_workflow(
                task.contract.workspace_id, task.workflow_id,
            )
            graph = self.graph_resolver.resolve(
                workflow_records,
                workspace_id=task.contract.workspace_id,
                workflow_id=task.workflow_id,
            )
            if task_id not in graph.ready_task_ids:
                raise TaskNotAdmissible(
                    "Task dependencies must all be succeeded before assignment"
                )

            agent_record = unit_of_work.get_agent(agent_id)
            if agent_record is None:
                raise AgentUnavailable("Agent does not exist")
            agent = agent_record.agent
            if agent.contract.workspace_id != task.contract.workspace_id:
                raise AgentUnavailable("Agent and Task must share workspace scope")
            if not set(task.contract.required_capabilities).issubset(agent.contract.capability_refs):
                raise AgentUnavailable("Agent declarations do not cover the Task required capabilities")
            if agent.state is not AgentState.DORMANT:
                raise AgentUnavailable("Agent must be DORMANT before assignment")
            active_agent_tasks = unit_of_work.connection.execute(
                """
                SELECT COUNT(*) AS count FROM tasks
                WHERE assigned_agent_id = ?
                  AND state NOT IN (?, ?, ?, ?)
                """,
                (
                    str(agent_id),
                    *(state.value for state in TERMINAL_STATES),
                ),
            ).fetchone()["count"]
            if active_agent_tasks:
                raise AgentUnavailable("Agent already owns a non-terminal Task")

            existing_lease = unit_of_work.get_active_task_lease(task_id)
            if existing_lease is not None:
                if now < existing_lease.lease.expires_at:
                    raise TaskAlreadyOwned("Task already has an unexpired execution lease")
                expired = existing_lease.lease.close(LeaseStatus.EXPIRED, at=now)
                unit_of_work.update_task_lease(
                    expired, expected_version=existing_lease.version,
                )
                previous_agent = unit_of_work.get_agent(expired.agent_id)
                if previous_agent is None:
                    raise AgentUnavailable("expired lease references a missing Agent")
                previous_contract = previous_agent.agent.contract
                expiry_event = DomainEvent.now(
                    event_type="task.lease_expired",
                    sequence=unit_of_work.next_task_event_sequence(task_id),
                    payload={
                        "lease_id": str(expired.lease_id),
                        "fencing_token": expired.fencing_token,
                        "status": expired.status.value,
                    },
                    workspace_id=previous_contract.workspace_id,
                    tab_id=previous_contract.tab_id,
                    conversation_id=previous_contract.conversation_id,
                    task_id=task_id,
                    agent_id=expired.agent_id,
                )
                unit_of_work.append_event(
                    expiry_event, outbox_destinations=outbox_destinations,
                )

            queued = task.transition(TaskState.QUEUED, at=now)
            queued_event = DomainEvent.now(
                event_type="task.state_changed",
                sequence=unit_of_work.next_task_event_sequence(task_id),
                payload={"state": queued.state.value},
                workspace_id=task.contract.workspace_id,
                task_id=task_id,
            )
            queued_record = unit_of_work.update_task(
                queued, queued_event, expected_version=task_record.version,
                outbox_destinations=outbox_destinations,
            )

            assigned = replace(
                queued,
                assigned_agent_id=agent_id,
                attempt_id=attempt_id,
                execution_session_id=execution_session_id,
            ).transition(TaskState.ASSIGNED, at=now)
            assigned_event = DomainEvent.now(
                event_type="task.state_changed",
                sequence=unit_of_work.next_task_event_sequence(task_id),
                payload={
                    "state": assigned.state.value,
                    "attempt_id": str(attempt_id),
                    "execution_session_id": str(execution_session_id),
                },
                workspace_id=task.contract.workspace_id,
                task_id=task_id,
                agent_id=agent_id,
                execution_session_id=execution_session_id,
            )
            assigned_record = unit_of_work.update_task(
                assigned, assigned_event, expected_version=queued_record.version,
                outbox_destinations=outbox_destinations,
            )

            active_agent = agent.transition(
                AgentState.ACTIVE,
                cause=AgentTransitionCause.TASK_ASSIGNED,
                at=now,
                task_id=task_id,
            )
            agent_event = DomainEvent.now(
                event_type="agent.state_changed",
                sequence=unit_of_work.next_task_event_sequence(task_id),
                payload={
                    "state": active_agent.state.value,
                    "version": active_agent.version,
                    "cause": AgentTransitionCause.TASK_ASSIGNED.value,
                },
                workspace_id=agent.contract.workspace_id,
                tab_id=agent.contract.tab_id,
                conversation_id=agent.contract.conversation_id,
                task_id=task_id,
                agent_id=agent_id,
            )
            active_agent_record = unit_of_work.update_agent(
                active_agent, agent_event, expected_version=agent_record.version,
                cause=AgentTransitionCause.TASK_ASSIGNED,
                task_id=task_id,
                outbox_destinations=outbox_destinations,
            )

            lease_expires_at = min(
                now + ttl,
                task.contract.deadline or now + ttl,
            )
            if admission_evidence is not None:
                # Keep the execution lease strictly inside the reservation window.
                # Compute this after acquiring the writer lock; a TTL derived before
                # the transaction can become longer than the remaining reservation
                # after lock contention.
                lease_expires_at = min(
                    lease_expires_at,
                    admission_evidence.expires_at - timedelta(seconds=1),
                )
            if lease_expires_at <= now:
                raise TaskNotAdmissible(
                    "admission reservation expires before a bounded Task lease can be issued"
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
                expires_at=lease_expires_at,
            )
            lease_record = unit_of_work.create_task_lease(lease)
            lease_event = DomainEvent.now(
                event_type="task.lease_acquired",
                sequence=unit_of_work.next_task_event_sequence(task_id),
                payload={
                    "lease_id": str(lease.lease_id),
                    "fencing_token": lease.fencing_token,
                    "lease_version": lease.version,
                    "status": lease.status.value,
                },
                workspace_id=agent.contract.workspace_id,
                tab_id=agent.contract.tab_id,
                conversation_id=agent.contract.conversation_id,
                task_id=task_id,
                agent_id=agent_id,
                execution_session_id=execution_session_id,
            )
            unit_of_work.append_event(
                lease_event, outbox_destinations=outbox_destinations,
            )
            return TaskAssignmentResult(
                task=assigned_record,
                agent=active_agent_record,
                lease=lease_record,
            )
