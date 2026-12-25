"""Fail-closed recovery test for an applied side effect with a lost remote acknowledgement."""
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import tempfile
import unittest
from pathlib import Path

from age_new.agent_runtime import AgentRuntime
from age_new.domain import (
    AcceptanceCriterion, AttemptId, ConversationId, ExecutionSessionId,
    OperationId, Task, TaskContract, TaskId, TaskState, TabId,
    WorkflowId, WorkspaceId,
)
from age_new.domain.events import DomainEvent
from age_new.persistence import (
    OperationIntent, OperationStatus, SQLiteDatabase, SupervisorAction,
)
from age_new.task_assignment import TaskAssignmentService
from age_new.task_leases import TaskLeaseManager
from age_new.task_recovery import TaskRecoveryBlocked, TaskRecoveryCoordinator
from age_new.task_supervisor import TaskSupervisor


class _MutableClock:
    def __init__(self):
        self.now = datetime.now(timezone.utc)

    def __call__(self):
        return self.now

    def advance(self, seconds: int):
        self.now += timedelta(seconds=seconds)
        return self.now


class UnknownOutcomeRecoveryBoundaryTests(unittest.TestCase):
    def test_applied_side_effect_with_lost_ack_is_not_retried_and_expired_worker_cannot_commit(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            database = SQLiteDatabase(root / "unknown-outcome.sqlite3")
            database.initialize()
            clock = _MutableClock()
            workspace_id = WorkspaceId("workspace-unknown-outcome")
            workflow_id = WorkflowId("workflow-unknown-outcome")
            task_id = TaskId("task-unknown-outcome")

            agent = AgentRuntime(database).ensure_primary_agent(
                workspace_id,
                TabId("tab-unknown-outcome"),
                ConversationId("conversation-unknown-outcome"),
            )
            task = Task(
                TaskContract(
                    task_id=task_id,
                    workspace_id=workspace_id,
                    goal="Perform one synthetic side effect and reconcile its outcome",
                    scope="Temporary local marker only",
                    acceptance_criteria=(
                        AcceptanceCriterion("effect", "The operation outcome is known", ("operation",)),
                    ),
                ),
                workflow_id=workflow_id,
                created_at=clock.now,
                updated_at=clock.now,
            )

            with database.transaction() as unit:
                created = DomainEvent.now(
                    event_type="task.created",
                    sequence=1,
                    payload={"state": task.state.value},
                    workspace_id=workspace_id,
                    task_id=task_id,
                )
                unit.create_task(task, created)
                clock.advance(1)
                current = unit.get_task(task_id)
                planned = current.task.transition(TaskState.PLANNED, at=clock.now)
                planned_event = DomainEvent.now(
                    event_type="task.state_changed",
                    sequence=unit.next_task_event_sequence(task_id),
                    payload={"state": planned.state.value},
                    workspace_id=workspace_id,
                    task_id=task_id,
                )
                unit.update_task(planned, planned_event, expected_version=current.version)
                clock.advance(1)
                current = unit.get_task(task_id)
                ready = current.task.transition(TaskState.READY, at=clock.now)
                ready_event = DomainEvent.now(
                    event_type="task.state_changed",
                    sequence=unit.next_task_event_sequence(task_id),
                    payload={"state": ready.state.value},
                    workspace_id=workspace_id,
                    task_id=task_id,
                )
                unit.update_task(ready, ready_event, expected_version=current.version)

            clock.advance(1)
            assignment = TaskAssignmentService(
                database, clock=clock,
            ).assign(
                task_id,
                agent.agent.contract.agent_id,
                AttemptId("attempt-unknown-outcome-1"),
                ExecutionSessionId("session-unknown-outcome-1"),
                lease_ttl_seconds=5,
            )
            lease = assignment.lease.lease

            clock.advance(1)
            running_at = clock.now
            with database.transaction() as unit:
                current = unit.get_task(task_id)
                running = current.task.transition(TaskState.RUNNING, at=running_at)
                running_event = DomainEvent.now(
                    event_type="task.state_changed",
                    sequence=unit.next_task_event_sequence(task_id),
                    payload={"state": running.state.value},
                    workspace_id=workspace_id,
                    task_id=task_id,
                    agent_id=agent.agent.contract.agent_id,
                    execution_session_id=lease.execution_session_id,
                )
                unit.update_task(
                    running,
                    running_event,
                    expected_version=current.version,
                    lease_id=lease.lease_id,
                    fencing_token=lease.fencing_token,
                    lease_now=running_at,
                )

            payload = b"synthetic-remote-side-effect-applied"
            intent = OperationIntent(
                operation_id=OperationId("operation-unknown-outcome"),
                task_id=task_id,
                attempt_id=lease.attempt_id,
                idempotency_key="unknown-outcome-effect-v1",
                operation_type="synthetic.remote.write",
                request_hash=sha256(payload).hexdigest(),
                created_at=clock.now,
            )
            with database.transaction() as unit:
                prepared_event = DomainEvent.now(
                    event_type="operation.prepared",
                    sequence=unit.next_task_event_sequence(task_id),
                    payload={"operation_id": str(intent.operation_id)},
                    workspace_id=workspace_id,
                    task_id=task_id,
                    agent_id=agent.agent.contract.agent_id,
                    execution_session_id=lease.execution_session_id,
                )
                operation, created = unit.prepare_operation(
                    intent,
                    prepared_event,
                    lease_id=lease.lease_id,
                    fencing_token=lease.fencing_token,
                    lease_now=clock.now,
                )
            self.assertTrue(created)
            self.assertEqual(operation.status, OperationStatus.PREPARED)

            # Simulate the remote system applying the operation while the
            # acknowledgement is lost. The marker is outside SQLite by design.
            remote_marker = root / "remote-system" / "applied.marker"
            remote_marker.parent.mkdir()
            remote_marker.write_bytes(payload)

            with database.transaction() as unit:
                unknown_event = DomainEvent.now(
                    event_type="operation.outcome_unknown",
                    sequence=unit.next_task_event_sequence(task_id),
                    payload={"operation_id": str(intent.operation_id)},
                    workspace_id=workspace_id,
                    task_id=task_id,
                    agent_id=agent.agent.contract.agent_id,
                    execution_session_id=lease.execution_session_id,
                )
                unknown, changed = unit.complete_operation(
                    intent.operation_id,
                    OperationStatus.OUTCOME_UNKNOWN,
                    unknown_event,
                    error_code="remote_ack_lost",
                    lease_id=lease.lease_id,
                    fencing_token=lease.fencing_token,
                    lease_now=clock.now,
                )
            self.assertTrue(changed)
            self.assertEqual(unknown.status, OperationStatus.OUTCOME_UNKNOWN)
            self.assertTrue(remote_marker.is_file())

            # Lease expiry invalidates the old worker. Supervisor records that
            # recovery requires reconciliation; it does not authorize a retry.
            clock.advance(6)
            expired = TaskLeaseManager(database, clock=clock).expire_due(limit=1)
            self.assertEqual(len(expired), 1)
            with database.transaction() as unit:
                events = unit.events.list_for_task(unit.connection, task_id)
            expiry_event = next(event for event in events if event.event_type == "task.lease_expired")
            supervisor = TaskSupervisor(database, clock=clock)
            decision = supervisor.handle_event(expiry_event.event_id)
            self.assertEqual(
                decision.decision.action,
                SupervisorAction.RECONCILIATION_REQUIRED,
            )

            # The old worker cannot report success after losing its lease fence.
            with self.assertRaises(ValueError):
                with database.transaction() as unit:
                    stale_success = DomainEvent.now(
                        event_type="operation.reconciled",
                        sequence=unit.next_task_event_sequence(task_id),
                        payload={"operation_id": str(intent.operation_id)},
                        workspace_id=workspace_id,
                        task_id=task_id,
                        agent_id=agent.agent.contract.agent_id,
                        execution_session_id=lease.execution_session_id,
                    )
                    unit.complete_operation(
                        intent.operation_id,
                        OperationStatus.SUCCEEDED,
                        stale_success,
                        result_ref="receipt:stale-worker",
                        lease_id=lease.lease_id,
                        fencing_token=lease.fencing_token,
                        lease_now=clock.now,
                    )

            coordinator = TaskRecoveryCoordinator(database, clock=clock)
            with self.assertRaisesRegex(TaskRecoveryBlocked, "reconciliation_required"):
                coordinator.prepare(task_id)

            with database.transaction() as unit:
                final_task = unit.get_task(task_id)
                final_operation = unit.get_operation(intent.operation_id)
                final_lease = unit.get_latest_task_lease(task_id)
            self.assertEqual(final_task.task.state, TaskState.RUNNING)
            self.assertEqual(final_task.task.attempt_id, lease.attempt_id)
            self.assertEqual(final_operation.status, OperationStatus.OUTCOME_UNKNOWN)
            self.assertEqual(final_lease.lease.status.value, "expired")
            self.assertTrue(remote_marker.is_file())


if __name__ == "__main__":
    unittest.main()
