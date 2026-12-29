"""Event-driven, idempotent Task coordination decisions for the Supervisor."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable

from age_new.domain.agents import AgentState, AgentTransitionCause
from age_new.domain.events import DomainEvent
from age_new.domain.ids import EventId, TaskId
from age_new.domain.tasks import TaskState
from age_new.persistence.database import SQLiteDatabase
from age_new.task_cancellation import TaskCancellationRegistry
from age_new.persistence.recovery import RecoveryDisposition, RecoveryPlanner
from age_new.persistence.supervisor_inbox import (
    SupervisorAction,
    SupervisorDecision,
)
from age_new.task_graph import TaskGraphResolver


class SupervisorError(RuntimeError):
    """Base Supervisor coordination error."""


class UnsupportedSupervisorEvent(SupervisorError):
    """The event is not a task-scoped event handled by this Supervisor."""


@dataclass(frozen=True, slots=True)
class SupervisorResult:
    decision: SupervisorDecision
    duplicate: bool


class TaskSupervisor:
    """Consumes durable Task events and records deterministic coordination decisions.

    The Supervisor reconciles each event against the latest durable Task and workflow
    state. It never trusts event payloads as the current state, executes work, assigns
    Agents, changes Task state, or starts a polling loop.
    """

    _EXECUTION_STATES = frozenset({
        TaskState.ASSIGNED,
        TaskState.RUNNING,
        TaskState.CHECKPOINTING,
        TaskState.RECOVERING,
    })
    _TERMINAL_STATES = frozenset({
        TaskState.SUCCEEDED,
        TaskState.FAILED,
        TaskState.CANCELLED,
        TaskState.TIMED_OUT,
    })

    def __init__(
        self,
        database: SQLiteDatabase,
        *,
        graph_resolver: TaskGraphResolver | None = None,
        recovery_planner: RecoveryPlanner | None = None,
        cancellation_registry: TaskCancellationRegistry | None = None,
        clock=None,
    ) -> None:
        if not callable(getattr(database, "transaction", None)):
            raise TypeError("database must provide transaction()")
        self.database = database
        self.graph_resolver = graph_resolver or TaskGraphResolver()
        self.recovery_planner = recovery_planner or RecoveryPlanner()
        if cancellation_registry is not None and not isinstance(
            cancellation_registry, TaskCancellationRegistry,
        ):
            raise TypeError("cancellation_registry must be TaskCancellationRegistry or None")
        self.cancellation_registry = cancellation_registry
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    def handle_event(self, event_id: EventId) -> SupervisorResult:
        if not isinstance(event_id, EventId):
            raise TypeError("event_id must be EventId")
        now = self.clock()
        if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("Supervisor clock must return a timezone-aware datetime")
        now = now.astimezone(timezone.utc)

        with self.database.transaction() as unit_of_work:
            previous = unit_of_work.get_supervisor_decision(event_id)
            if previous is not None:
                return SupervisorResult(previous.decision, duplicate=True)

            event = unit_of_work.events.get(unit_of_work.connection, event_id)
            if event is None:
                raise KeyError("Supervisor event does not exist")
            if (
                event.task_id is None
                or not event.event_type.startswith(("task.", "operation."))
            ):
                raise UnsupportedSupervisorEvent(
                    "Supervisor requires a task-scoped task.* or operation.* event"
                )
            task_record = unit_of_work.get_task(event.task_id)
            if task_record is None:
                raise SupervisorError("event references a missing durable Task")
            task = task_record.task
            if event.workspace_id != task.contract.workspace_id:
                raise SupervisorError("event and Task workspace scopes do not match")

            records = unit_of_work.list_tasks_for_workflow(
                task.contract.workspace_id, task.workflow_id,
            )
            graph = self.graph_resolver.resolve(
                records,
                workspace_id=task.contract.workspace_id,
                workflow_id=task.workflow_id,
            )
            by_id = {record.task.contract.task_id: record for record in records}
            plan = self.recovery_planner.plan(
                task_record,
                unit_of_work.latest_checkpoint(task.contract.task_id),
                unit_of_work.list_task_operations(task.contract.task_id),
            )
            action, reason = self._decide(
                task_record,
                plan,
                graph,
                by_id,
                unit_of_work.get_active_task_lease(task.contract.task_id),
                now,
            )
            self._reconcile_agent(unit_of_work, task_record, now, event)
            if (
                self.cancellation_registry is not None
                and (
                    task.state not in self._EXECUTION_STATES
                    or event.event_type == "task.lease_expired"
                )
            ):
                self.cancellation_registry.cancel(
                    task.contract.task_id,
                    reason=(
                        "task_lease_expired"
                        if event.event_type == "task.lease_expired"
                        else f"task_state_{task.state.name.lower()}"
                    ),
                )
            decision = SupervisorDecision(
                event_id=event.event_id,
                task_id=task.contract.task_id,
                event_sequence=event.sequence,
                observed_task_version=task_record.version,
                task_state=task.state,
                action=action,
                reason=reason,
                ready_task_ids=graph.ready_task_ids,
                processed_at=now,
            )
            stored = unit_of_work.record_supervisor_decision(decision)
            return SupervisorResult(stored.decision, duplicate=False)


    @staticmethod
    def _reconcile_agent(unit_of_work, task_record, now: datetime, event) -> None:
        task = task_record.task
        agent_id = task.assigned_agent_id
        if agent_id is None:
            return
        agent_record = unit_of_work.get_agent(agent_id)
        if agent_record is None:
            raise SupervisorError("assigned Task references a missing Agent")
        agent = agent_record.agent
        if agent.contract.workspace_id != task.contract.workspace_id:
            raise SupervisorError("assigned Agent and Task workspace scopes do not match")

        target = None
        cause = None
        if (
            event.event_type == "task.lease_expired"
            and task.state in TaskSupervisor._EXECUTION_STATES
            and agent.state is AgentState.ACTIVE
        ):
            active_lease = unit_of_work.get_active_task_lease(task.contract.task_id)
            if active_lease is None or now >= active_lease.lease.expires_at:
                target = AgentState.DORMANT
                cause = AgentTransitionCause.TASK_LEASE_EXPIRED
        if target is None and task.state is TaskState.BLOCKED and agent.state is AgentState.ACTIVE:
            target = AgentState.BLOCKED
            cause = AgentTransitionCause.TASK_BLOCKED
        elif target is None and task.state in {TaskState.WAITING_USER, TaskState.WAITING_EXTERNAL} and agent.state in {
            AgentState.ACTIVE, AgentState.BLOCKED,
        }:
            target = AgentState.DORMANT
            cause = AgentTransitionCause.TASK_WAITING
        elif target is None and task.state in TaskSupervisor._TERMINAL_STATES and agent.state in {
            AgentState.ACTIVE, AgentState.BLOCKED,
        }:
            target = AgentState.DORMANT
            cause = AgentTransitionCause.TASK_FINISHED
        elif target is None and task.state in {TaskState.READY, TaskState.QUEUED} and agent.state is AgentState.ACTIVE:
            target = AgentState.DORMANT
            cause = AgentTransitionCause.TASK_REQUEUED
        elif target is None and task.state in {TaskState.READY, TaskState.QUEUED} and agent.state is AgentState.BLOCKED:
            target = AgentState.DORMANT
            cause = AgentTransitionCause.TASK_UNBLOCKED

        if target is None or cause is None:
            return
        updated = agent.transition(
            target, cause=cause, at=now, task_id=task.contract.task_id,
        )
        event = DomainEvent.now(
            event_type="agent.state_changed",
            sequence=unit_of_work.next_task_event_sequence(task.contract.task_id),
            payload={
                "state": updated.state.value,
                "version": updated.version,
                "cause": cause.value,
            },
            workspace_id=agent.contract.workspace_id,
            tab_id=agent.contract.tab_id,
            conversation_id=agent.contract.conversation_id,
            task_id=task.contract.task_id,
            agent_id=agent.contract.agent_id,
            causation_id=event.event_id,
        )
        unit_of_work.update_agent(
            updated,
            event,
            expected_version=agent_record.version,
            cause=cause,
            task_id=task.contract.task_id,
        )

    @classmethod
    def _decide(
        cls,
        task_record,
        plan,
        graph,
        by_id,
        active_lease,
        now: datetime,
    ) -> tuple[SupervisorAction, str]:
        task = task_record.task
        task_id = task.contract.task_id
        if task.state in cls._TERMINAL_STATES:
            return SupervisorAction.TERMINAL, "Task is terminal and must never be reopened"
        if task.contract.deadline is not None and now >= task.contract.deadline:
            return SupervisorAction.DEADLINE_EXPIRED, "Task deadline has passed"
        if task.state is TaskState.WAITING_USER:
            return SupervisorAction.WAITING_USER, "Task requires explicit user input"
        if task.state is TaskState.WAITING_EXTERNAL:
            return SupervisorAction.WAITING_EXTERNAL, "External adapter state must be reconciled"
        if task.state is TaskState.BLOCKED:
            return SupervisorAction.BLOCKED, "Task remains blocked until its condition is resolved"
        if task.state is TaskState.READY:
            if task_id in graph.ready_task_ids:
                return SupervisorAction.READY_FOR_ADMISSION, "All dependencies succeeded; Task is ready for admission"
            if task_id in graph.blocked_task_ids:
                return SupervisorAction.BLOCKED_DEPENDENCY, "A dependency is failed or blocked"
            return SupervisorAction.WAITING_DEPENDENCIES, "Task dependencies have not all succeeded"
        if task.state is TaskState.QUEUED:
            return SupervisorAction.WAITING_ADMISSION, "Task is queued and awaits bounded admission"
        if task.state in cls._EXECUTION_STATES:
            if active_lease is not None and now < active_lease.lease.expires_at:
                return SupervisorAction.ACTIVE_EXECUTION, "An unexpired fenced lease owns this Task"
            if plan.disposition is RecoveryDisposition.RECONCILIATION_REQUIRED:
                return SupervisorAction.RECONCILIATION_REQUIRED, plan.reason
            if plan.disposition is RecoveryDisposition.MANUAL_INTERVENTION:
                return SupervisorAction.MANUAL_INTERVENTION, plan.reason
            if any(
                by_id[dependency].task.state is not TaskState.SUCCEEDED
                for dependency in task.dependencies
            ):
                return SupervisorAction.WAITING_DEPENDENCIES, "Task dependencies must succeed before recovery"
            if plan.may_resume_after_prerequisites:
                return SupervisorAction.RECOVERY_CANDIDATE, plan.reason
            return SupervisorAction.MANUAL_INTERVENTION, plan.reason
        return SupervisorAction.NOT_READY, "Task has not reached a schedulable lifecycle state"



class TaskSupervisorTransport:
    """Local Outbox adapter that delivers task events to the durable Supervisor inbox."""

    DESTINATION = "task-supervisor"

    def __init__(
        self,
        supervisor: TaskSupervisor,
        *,
        decision_handler: Callable[[SupervisorDecision], object] | None = None,
    ) -> None:
        if not isinstance(supervisor, TaskSupervisor):
            raise TypeError("supervisor must be TaskSupervisor")
        if decision_handler is not None and not callable(decision_handler):
            raise TypeError("decision_handler must be callable or None")
        self.supervisor = supervisor
        self.decision_handler = decision_handler

    def publish(self, destination: str, event: DomainEvent) -> None:
        if destination != self.DESTINATION:
            raise ValueError("TaskSupervisorTransport only handles the task-supervisor destination")
        if not isinstance(event, DomainEvent):
            raise TypeError("event must be DomainEvent")
        result = self.supervisor.handle_event(event.event_id)
        if self.decision_handler is not None:
            self.decision_handler(result.decision)
