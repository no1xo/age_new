"""Bounded admission coordination over durable Tasks and fenced assignment."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from enum import StrEnum
import math
from typing import Callable, Protocol

from age_new.domain.events import DomainEvent
from age_new.domain.ids import TaskId, WorkflowId, WorkspaceId
from age_new.domain.tasks import TaskAdmissionEvidence, TaskState
from age_new.fair_scheduler import (
    DuplicateScheduledTask,
    FairTaskScheduler,
    SchedulerQueueFull,
)
from age_new.persistence.database import SQLiteDatabase
from age_new.persistence.task_repository import TaskRecord
from age_new.persistence.supervisor_inbox import SupervisorAction, SupervisorDecision
from age_new.task_assignment import (
    AgentUnavailable,
    TaskAssignmentResult,
    TaskAlreadyOwned,
    TaskAssignmentDeadlineExpired,
    TaskAssignmentService,
    TaskNotAdmissible,
)
from age_new.task_graph import TaskGraphResolver


class TaskAdmissionError(RuntimeError):
    """Base admission coordination failure."""


class TaskAdmissionGate(Protocol):
    """Trusted host adapter for separate Policy Runtime and Resource Governor checks.

    Implementations must return evidence only after both authority and resource
    admission succeed. They must resolve TaskContract.created_by_principal_id
    against the trusted identity source, verify the principal is still eligible
    and belongs to the Task workspace, and evaluate policy as that principal.
    The persisted ID is an identity reference, not a credential or proof of
    authentication. Agent capability declarations are suitability metadata and
    never replace this gate or per-operation Policy Runtime checks.
    """

    def evaluate(self, task_record: TaskRecord) -> TaskAdmissionEvidence | None:
        """Reserve both gates and return evidence; None must retain no reservation."""

    def renew(
        self, evidence: TaskAdmissionEvidence, *, expires_at: datetime,
    ) -> TaskAdmissionEvidence:
        """Extend an active reservation and return its replacement evidence."""

    def release(self, evidence: TaskAdmissionEvidence) -> None:
        """Idempotently release a reservation on deferral or non-running Task state."""


class TaskAdmissionStatus(StrEnum):
    ASSIGNED = "assigned"
    DEFERRED = "deferred"
    STALE = "stale"


@dataclass(frozen=True, slots=True)
class TaskAdmissionQueueResult:
    ready: int
    enqueued: int
    duplicates: int
    capacity_reached: bool


@dataclass(frozen=True, slots=True)
class TaskAdmissionResult:
    status: TaskAdmissionStatus
    task_id: TaskId | None
    assignment: TaskAssignmentResult | None = None
    admission_evidence: TaskAdmissionEvidence | None = None
    reason: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.status, TaskAdmissionStatus):
            raise TypeError("status must be TaskAdmissionStatus")
        if self.task_id is not None and not isinstance(self.task_id, TaskId):
            raise TypeError("task_id must be TaskId or None")
        if self.status is TaskAdmissionStatus.ASSIGNED and (
            self.assignment is None or not isinstance(self.admission_evidence, TaskAdmissionEvidence)
        ):
            raise ValueError("assigned admission result requires assignment and admission evidence")
        if self.status is not TaskAdmissionStatus.ASSIGNED and (
            self.assignment is not None or self.admission_evidence is not None
        ):
            raise ValueError("non-assigned admission result cannot contain assignment evidence")
        if not isinstance(self.reason, str):
            raise TypeError("reason must be a string")


class TaskAdmissionCoordinator:
    """Bridges Supervisor readiness, fair scheduling, admission gates, and assignment.

    The scheduler is process-local and is rebuilt from durable Task records after
    restart. This coordinator does not start workers, execute model turns, or bypass
    Policy Runtime. Admission is explicit and bounded: callers invoke one scheduling
    step after event delivery or a resource-capacity change.
    """

    def __init__(
        self,
        database: SQLiteDatabase,
        scheduler: FairTaskScheduler,
        assignment_service: TaskAssignmentService,
        admission_gate: TaskAdmissionGate,
        *,
        graph_resolver: TaskGraphResolver | None = None,
        lease_ttl_seconds: int | float = 60,
        outbox_destinations: tuple[str, ...] = (),
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if not callable(getattr(database, "transaction", None)):
            raise TypeError("database must provide transaction()")
        if not isinstance(scheduler, FairTaskScheduler):
            raise TypeError("scheduler must be FairTaskScheduler")
        if not isinstance(assignment_service, TaskAssignmentService):
            raise TypeError("assignment_service must be TaskAssignmentService")
        if assignment_service.database is not database:
            raise ValueError("admission coordinator and assignment service must share one database")
        if not callable(getattr(admission_gate, "evaluate", None)) or not callable(
            getattr(admission_gate, "release", None)
        ):
            raise TypeError("admission_gate must provide evaluate() and release()")
        if (
            isinstance(lease_ttl_seconds, bool)
            or not isinstance(lease_ttl_seconds, (int, float))
            or not math.isfinite(lease_ttl_seconds)
            or lease_ttl_seconds <= 0
        ):
            raise ValueError("lease_ttl_seconds must be finite and positive")
        if isinstance(outbox_destinations, str) or any(
            not isinstance(item, str) or not item.strip()
            for item in outbox_destinations
        ):
            raise ValueError("outbox_destinations must contain non-empty destination strings")
        if clock is not None and not callable(clock):
            raise TypeError("clock must be callable")
        self.database = database
        self.scheduler = scheduler
        self.assignment_service = assignment_service
        self.admission_gate = admission_gate
        self.graph_resolver = graph_resolver or TaskGraphResolver()
        self.lease_ttl_seconds = lease_ttl_seconds
        self.outbox_destinations = tuple(outbox_destinations)
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    def refresh_ready_tasks(
        self,
        workspace_id: WorkspaceId,
        workflow_id: WorkflowId | None,
    ) -> TaskAdmissionQueueResult:
        """Rebuild this workflow's schedulable set from authoritative durable state."""
        with self.database.transaction() as unit_of_work:
            records = unit_of_work.list_tasks_for_workflow(workspace_id, workflow_id)
        graph = self.graph_resolver.resolve(
            records, workspace_id=workspace_id, workflow_id=workflow_id,
        )
        by_id = {record.task.contract.task_id: record for record in records}
        enqueued = 0
        duplicates = 0
        capacity_reached = False
        for task_id in graph.ready_task_ids:
            try:
                self.scheduler.enqueue_task(by_id[task_id].task)
                enqueued += 1
            except DuplicateScheduledTask:
                duplicates += 1
            except SchedulerQueueFull:
                capacity_reached = True
                break
        return TaskAdmissionQueueResult(
            ready=len(graph.ready_task_ids),
            enqueued=enqueued,
            duplicates=duplicates,
            capacity_reached=capacity_reached,
        )

    def refresh_workspace_ready_tasks(
        self,
        workspace_id: WorkspaceId,
    ) -> TaskAdmissionQueueResult:
        """Rehydrate all workflow queues for a workspace after process restart."""
        if not isinstance(workspace_id, WorkspaceId):
            raise TypeError("workspace_id must be WorkspaceId")
        with self.database.transaction() as unit_of_work:
            records = unit_of_work.list_tasks_for_workspace(workspace_id)
        workflows = {}
        for record in records:
            workflows.setdefault(record.task.workflow_id, []).append(record)

        ready = 0
        enqueued = 0
        duplicates = 0
        capacity_reached = False
        for workflow_id, workflow_records in workflows.items():
            graph = self.graph_resolver.resolve(
                tuple(workflow_records),
                workspace_id=workspace_id,
                workflow_id=workflow_id,
            )
            by_id = {
                record.task.contract.task_id: record
                for record in workflow_records
            }
            ready += len(graph.ready_task_ids)
            for task_id in graph.ready_task_ids:
                if capacity_reached:
                    continue
                try:
                    self.scheduler.enqueue_task(by_id[task_id].task)
                    enqueued += 1
                except DuplicateScheduledTask:
                    duplicates += 1
                except SchedulerQueueFull:
                    capacity_reached = True
        return TaskAdmissionQueueResult(
            ready=ready,
            enqueued=enqueued,
            duplicates=duplicates,
            capacity_reached=capacity_reached,
        )

    def enqueue_supervisor_decision(
        self,
        decision: SupervisorDecision,
    ) -> TaskAdmissionQueueResult:
        """Queue only the ready IDs explicitly emitted by a durable Supervisor decision."""
        if not isinstance(decision, SupervisorDecision):
            raise TypeError("decision must be SupervisorDecision")
        if decision.action is not SupervisorAction.ACTIVE_EXECUTION:
            self.release_task_reservation(decision.task_id)
        if decision.action is not SupervisorAction.READY_FOR_ADMISSION:
            return TaskAdmissionQueueResult(ready=0, enqueued=0, duplicates=0, capacity_reached=False)
        with self.database.transaction() as unit_of_work:
            records = tuple(
                record
                for task_id in decision.ready_task_ids
                if (record := unit_of_work.get_task(task_id)) is not None
                and record.task.state is TaskState.READY
            )
        enqueued = 0
        duplicates = 0
        capacity_reached = False
        for record in records:
            try:
                self.scheduler.enqueue_task(record.task)
                enqueued += 1
            except DuplicateScheduledTask:
                duplicates += 1
            except SchedulerQueueFull:
                capacity_reached = True
                break
        return TaskAdmissionQueueResult(
            ready=len(records),
            enqueued=enqueued,
            duplicates=duplicates,
            capacity_reached=capacity_reached,
        )

    def release_task_reservation(self, task_id: TaskId) -> bool:
        """Release the latest persisted admission reservation for a non-running Task.

        Gate release must be idempotent because Outbox delivery is at-least-once.
        The admission event is the durable source needed to recover this cleanup
        after a CoreRuntime restart.
        """
        if not isinstance(task_id, TaskId):
            raise TypeError("task_id must be TaskId")
        with self.database.transaction() as unit_of_work:
            events = unit_of_work.events.list_for_task(
                unit_of_work.connection, task_id,
            )
        admission_event = next(
            (
                event for event in reversed(events)
                if event.event_type in {"task.admission_accepted", "task.admission_renewed"}
            ),
            None,
        )
        if admission_event is None:
            return False
        payload = admission_event.payload
        evidence = TaskAdmissionEvidence(
            task_id=task_id,
            workspace_id=admission_event.workspace_id,
            task_version=payload["task_version"],
            policy_decision_ref=payload["policy_decision_ref"],
            resource_reservation_ref=payload["resource_reservation_ref"],
            evaluated_at=(
                datetime.fromisoformat(payload["evaluated_at"])
                if "evaluated_at" in payload else admission_event.timestamp
            ),
            expires_at=datetime.fromisoformat(payload["expires_at"]),
        )
        self.admission_gate.release(evidence)
        return True

    def renew_reservation(
        self,
        evidence: TaskAdmissionEvidence,
        *,
        expires_at: datetime,
    ) -> TaskAdmissionEvidence:
        """Renew an active admission reservation and durably record its latest evidence.

        The host must coordinate this explicit operation with Task-lease heartbeats.
        No background renewal loop is started. The gate operation happens outside a
        database transaction; after it succeeds, the durable event is appended only
        if the Task is still assigned/running and the evidence is still current.
        """
        if not isinstance(evidence, TaskAdmissionEvidence):
            raise TypeError("evidence must be TaskAdmissionEvidence")
        if not isinstance(expires_at, datetime) or expires_at.tzinfo is None or expires_at.utcoffset() is None:
            raise ValueError("expires_at must be a timezone-aware datetime")
        expires_at = expires_at.astimezone(timezone.utc)
        renew = getattr(self.admission_gate, "renew", None)
        if not callable(renew):
            raise TaskAdmissionError("configured admission gate does not support reservation renewal")

        with self.database.transaction() as unit_of_work:
            task_record = unit_of_work.get_task(evidence.task_id)
            events = unit_of_work.events.list_for_task(
                unit_of_work.connection, evidence.task_id,
            )
        # Sample after the read transaction has acquired and released the writer
        # lock; lock contention must not let an already-expired reservation renew.
        now = self.clock()
        if expires_at <= max(now, evidence.expires_at):
            raise ValueError("renewed expiry must extend the current unexpired reservation")
        if task_record is None or task_record.task.state not in {
            TaskState.ASSIGNED, TaskState.RUNNING,
        }:
            raise TaskAdmissionError("only an assigned or running Task can renew admission")
        latest_event = next((
            event for event in reversed(events)
            if event.event_type in {"task.admission_accepted", "task.admission_renewed"}
        ), None)
        if latest_event is None:
            raise TaskAdmissionError("Task has no durable admission reservation")
        payload = latest_event.payload
        current_evidence = TaskAdmissionEvidence(
            task_id=evidence.task_id,
            workspace_id=latest_event.workspace_id,
            task_version=payload["task_version"],
            policy_decision_ref=payload["policy_decision_ref"],
            resource_reservation_ref=payload["resource_reservation_ref"],
            evaluated_at=(
                datetime.fromisoformat(payload["evaluated_at"])
                if "evaluated_at" in payload else latest_event.timestamp
            ),
            expires_at=datetime.fromisoformat(payload["expires_at"]),
        )
        if current_evidence != evidence:
            raise TaskAdmissionError("admission evidence is stale; a newer reservation is already recorded")

        renewed = renew(evidence, expires_at=expires_at)
        if not isinstance(renewed, TaskAdmissionEvidence):
            raise TaskAdmissionError("admission gate renewal must return TaskAdmissionEvidence")
        if (
            renewed.task_id != evidence.task_id
            or renewed.workspace_id != evidence.workspace_id
            or renewed.task_version != evidence.task_version
            or renewed.expires_at < expires_at
            or renewed.expires_at <= evidence.expires_at
            or renewed.evaluated_at < evidence.evaluated_at
        ):
            # Cleanup is safe only for a distinct reservation returned for the same
            # Task/workspace. Never release a foreign scope or an in-place reservation
            # that may still be the durable reservation represented by `evidence`.
            same_scope = (
                renewed.task_id == evidence.task_id
                and renewed.workspace_id == evidence.workspace_id
            )
            is_distinct_reservation = (
                renewed.resource_reservation_ref != evidence.resource_reservation_ref
            )
            if same_scope and is_distinct_reservation:
                try:
                    self.admission_gate.release(renewed)
                except Exception as release_error:
                    raise TaskAdmissionError("invalid renewed evidence and reservation cleanup failed") from release_error
            raise TaskAdmissionError("admission gate returned invalid or non-extending renewal evidence")

        try:
            with self.database.transaction() as unit_of_work:
                current_task = unit_of_work.get_task(evidence.task_id)
                current_events = unit_of_work.events.list_for_task(
                    unit_of_work.connection, evidence.task_id,
                )
                latest = next((
                    event for event in reversed(current_events)
                    if event.event_type in {"task.admission_accepted", "task.admission_renewed"}
                ), None)
                if (
                    current_task is None
                    or current_task.task.state not in {TaskState.ASSIGNED, TaskState.RUNNING}
                    or latest is None
                ):
                    raise TaskAdmissionError("Task or admission reservation changed during renewal")
                latest_payload = latest.payload
                latest_evidence = TaskAdmissionEvidence(
                    task_id=evidence.task_id,
                    workspace_id=latest.workspace_id,
                    task_version=latest_payload["task_version"],
                    policy_decision_ref=latest_payload["policy_decision_ref"],
                    resource_reservation_ref=latest_payload["resource_reservation_ref"],
                    evaluated_at=(
                        datetime.fromisoformat(latest_payload["evaluated_at"])
                        if "evaluated_at" in latest_payload else latest.timestamp
                    ),
                    expires_at=datetime.fromisoformat(latest_payload["expires_at"]),
                )
                if latest_evidence != evidence:
                    raise TaskAdmissionError("Task or admission reservation changed during renewal")
                # The external gate may take long enough to consume the renewed
                # reservation window. Recheck only after this transaction has
                # acquired the writer lock and immediately before durable append.
                if renewed.expires_at <= self.clock():
                    raise TaskAdmissionError(
                        "renewed admission reservation expired before durable recording"
                    )
                event = DomainEvent.now(
                    event_type="task.admission_renewed",
                    sequence=unit_of_work.next_task_event_sequence(evidence.task_id),
                    payload={
                        "task_version": renewed.task_version,
                        "policy_decision_ref": renewed.policy_decision_ref,
                        "resource_reservation_ref": renewed.resource_reservation_ref,
                        "evaluated_at": renewed.evaluated_at.isoformat(),
                        "expires_at": renewed.expires_at.isoformat(),
                    },
                    workspace_id=renewed.workspace_id,
                    task_id=evidence.task_id,
                )
                unit_of_work.append_event(event)
        except Exception as error:
            # A renewal may update a reservation in place and retain its reference.
            # Releasing that same reference after a failed compare-and-append could
            # revoke the reservation recorded by the winning concurrent renewal.
            if renewed.resource_reservation_ref != evidence.resource_reservation_ref:
                try:
                    self.admission_gate.release(renewed)
                except Exception as release_error:
                    raise TaskAdmissionError("renewal persistence failed and reservation cleanup failed") from release_error
            if isinstance(error, TaskAdmissionError):
                raise
            raise TaskAdmissionError("renewed reservation could not be durably recorded") from error
        return renewed

    def release_reservation(self, evidence: TaskAdmissionEvidence) -> None:
        """Release a successful Task's admission reservation after its lifecycle ends."""
        if not isinstance(evidence, TaskAdmissionEvidence):
            raise TypeError("evidence must be TaskAdmissionEvidence")
        self.admission_gate.release(evidence)

    def admit_next(self) -> TaskAdmissionResult | None:
        """Evaluate and assign at most one scheduled Task; never starts its worker."""
        scheduled = self.scheduler.dequeue()
        if scheduled is None:
            return None
        task_id = TaskId(scheduled.task_id)
        with self.database.transaction() as unit_of_work:
            task_record = unit_of_work.get_task(task_id)
        if task_record is None or task_record.task.state is not TaskState.READY:
            return TaskAdmissionResult(
                TaskAdmissionStatus.STALE, task_id,
                reason="durable Task is missing or no longer READY",
            )

        creator_principal_id = task_record.task.contract.created_by_principal_id
        if creator_principal_id is None:
            return TaskAdmissionResult(
                TaskAdmissionStatus.STALE, task_id,
                reason=(
                    "Task has no trusted creator principal; legacy/system Tasks "
                    "must be explicitly re-attributed before admission"
                ),
            )

        evidence = self.admission_gate.evaluate(task_record)
        if evidence is None:
            return TaskAdmissionResult(
                TaskAdmissionStatus.DEFERRED, task_id,
                reason="Policy Runtime or Resource Governor deferred admission",
            )
        if not isinstance(evidence, TaskAdmissionEvidence):
            raise TypeError("admission gate must return TaskAdmissionEvidence or None")
        if (
            evidence.task_id != task_id
            or evidence.workspace_id != task_record.task.contract.workspace_id
            or evidence.task_version != task_record.version
        ):
            # A gate may return malformed or foreign-scope evidence. Only release
            # reservations that are demonstrably scoped to the Task being admitted;
            # passing foreign evidence to a trusted host adapter could revoke an
            # unrelated Task/workspace reservation.
            same_scope = (
                evidence.task_id == task_id
                and evidence.workspace_id == task_record.task.contract.workspace_id
            )
            if same_scope:
                try:
                    self.admission_gate.release(evidence)
                except Exception as release_error:
                    raise TaskAdmissionError("admission evidence was invalid and reservation release failed") from release_error
            raise TaskAdmissionError("admission gate returned evidence for a different or stale Task")

        remaining_seconds = (evidence.expires_at - self.clock()).total_seconds() - 1.0
        effective_ttl = min(float(self.lease_ttl_seconds), remaining_seconds)
        if effective_ttl < 1:
            self.admission_gate.release(evidence)
            return TaskAdmissionResult(
                TaskAdmissionStatus.STALE, task_id,
                reason="admission reservation expires before a bounded Task lease can be issued",
            )
        try:
            assignment = self.assignment_service.assign_first_compatible_agent(
                task_id,
                admission_evidence=evidence,
                lease_ttl_seconds=effective_ttl,
                outbox_destinations=self.outbox_destinations,
            )
        except AgentUnavailable as error:
            self.admission_gate.release(evidence)
            return TaskAdmissionResult(
                TaskAdmissionStatus.DEFERRED, task_id,
                reason=str(error),
            )
        except (TaskNotAdmissible, TaskAlreadyOwned, TaskAssignmentDeadlineExpired) as error:
            self.admission_gate.release(evidence)
            return TaskAdmissionResult(
                TaskAdmissionStatus.STALE, task_id,
                reason=str(error),
            )
        return TaskAdmissionResult(
            TaskAdmissionStatus.ASSIGNED, task_id,
            assignment=assignment, admission_evidence=evidence,
        )
