import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

from age_new.agent_runtime import AgentRuntime
from age_new.domain import (
    AcceptanceCriterion, AgentState, AttemptId, CheckpointId, ConversationId,
    DomainEvent, ExecutionSessionId, OperationId, Task, TaskContract, TaskId,
    TaskState, TabId, WorkflowId, WorkspaceId,
)
from age_new.persistence import (
    Checkpoint, OperationIntent, RecoveryDisposition, SQLiteDatabase,
)
from age_new.task_assignment import TaskAssignmentService
from age_new.task_leases import TaskLeaseManager
from age_new.task_recovery import TaskRecoveryBlocked, TaskRecoveryCoordinator
from age_new.task_supervisor import TaskSupervisor


class TaskRecoveryCoordinatorTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.database = SQLiteDatabase(Path(self.temp_dir.name) / "recovery.sqlite3")
        self.database.initialize()
        self.now = datetime.now(timezone.utc) + timedelta(seconds=10)
        self.workspace_id = WorkspaceId("workspace-1")
        self.workflow_id = WorkflowId("workflow-1")
        self.agent_runtime = AgentRuntime(self.database)
        self.assignment = TaskAssignmentService(
            self.database, clock=lambda: self.now,
        )
        self.supervisor = TaskSupervisor(
            self.database, clock=lambda: self.now,
        )
        self.coordinator = TaskRecoveryCoordinator(
            self.database, clock=lambda: self.now,
        )

    def tearDown(self):
        self.temp_dir.cleanup()

    def create_running_task(self, task_id="recover-me", *, deadline=None):
        agent = self.agent_runtime.ensure_primary_agent(
            self.workspace_id, TabId(f"tab-{task_id}"),
            ConversationId(f"conversation-{task_id}"),
        )
        task = Task(
            TaskContract(
                task_id=TaskId(task_id),
                workspace_id=self.workspace_id,
                goal="Recover safely after lease expiry",
                scope="No checkpoint or unresolved side effects",
                acceptance_criteria=(
                    AcceptanceCriterion("required", "Complete", ("test",)),
                ),
                deadline=deadline,
            ),
            workflow_id=self.workflow_id,
        )
        with self.database.transaction() as unit_of_work:
            unit_of_work.create_task(
                task,
                DomainEvent.now(
                    event_type="task.created", sequence=1,
                    payload={"state": task.state.value},
                    task_id=task.contract.task_id,
                    workspace_id=self.workspace_id,
                ),
            )
            planned = task.transition(TaskState.PLANNED, at=self.now)
            unit_of_work.update_task(
                planned,
                DomainEvent.now(
                    event_type="task.state_changed", sequence=2,
                    payload={"state": planned.state.value},
                    task_id=task.contract.task_id,
                    workspace_id=self.workspace_id,
                ),
                expected_version=1,
            )
            ready = planned.transition(TaskState.READY, at=self.now)
            unit_of_work.update_task(
                ready,
                DomainEvent.now(
                    event_type="task.state_changed", sequence=3,
                    payload={"state": ready.state.value},
                    task_id=task.contract.task_id,
                    workspace_id=self.workspace_id,
                ),
                expected_version=2,
            )

        agent_id = agent.agent.contract.agent_id
        attempt_id = AttemptId(f"attempt-{task_id}-1")
        session_id = ExecutionSessionId(f"session-{task_id}-1")
        assigned = self.assignment.assign(
            task.contract.task_id, agent_id, attempt_id, session_id,
            lease_ttl_seconds=5,
        )
        lease = assigned.lease.lease
        running_at = self.now + timedelta(seconds=1)
        with self.database.transaction() as unit_of_work:
            current = unit_of_work.get_task(task.contract.task_id)
            running = current.task.transition(TaskState.RUNNING, at=running_at)
            event = DomainEvent.now(
                event_type="task.state_changed",
                sequence=unit_of_work.next_task_event_sequence(task.contract.task_id),
                payload={"state": running.state.value},
                workspace_id=self.workspace_id,
                task_id=task.contract.task_id,
                agent_id=agent_id,
                execution_session_id=session_id,
            )
            unit_of_work.update_task(
                running, event, expected_version=current.version,
                lease_id=lease.lease_id, fencing_token=lease.fencing_token,
                lease_now=running_at,
            )
        return task.contract.task_id, agent_id, attempt_id, session_id, lease

    def expire_and_supervise(self, task_id, lease):
        self.now = lease.expires_at + timedelta(seconds=1)
        manager = TaskLeaseManager(self.database, clock=lambda: self.now)
        expired = manager.expire_due(limit=10)
        self.assertEqual(len(expired), 1)
        with self.database.transaction() as unit_of_work:
            events = unit_of_work.events.list_for_task(
                unit_of_work.connection, task_id,
            )
        event = next(item for item in events if item.event_type == "task.lease_expired")
        result = self.supervisor.handle_event(event.event_id)
        return result

    def test_safe_expired_execution_is_prepared_for_fresh_assignment(self):
        task_id, old_agent_id, old_attempt, old_session, lease = self.create_running_task()
        decision = self.expire_and_supervise(task_id, lease)
        self.assertEqual(decision.decision.action.value, "recovery_candidate")
        self.assertEqual(
            self.agent_runtime.get_agent(old_agent_id).agent.state,
            AgentState.DORMANT,
        )

        result = self.coordinator.prepare(task_id)
        self.assertEqual(
            result.plan.disposition, RecoveryDisposition.RESTART_SAFE_BOUNDARY,
        )
        self.assertEqual(result.task.task.state, TaskState.READY)
        self.assertIsNone(result.task.task.assigned_agent_id)
        self.assertIsNone(result.task.task.attempt_id)
        self.assertIsNone(result.task.task.execution_session_id)
        self.assertEqual(result.expired_lease.lease.lease_id, lease.lease_id)

        with self.database.transaction() as unit_of_work:
            events = unit_of_work.events.list_for_task(
                unit_of_work.connection, task_id,
            )
        self.assertEqual(
            tuple(item.event_type for item in events[-3:]),
            (
                "task.recovery_started",
                "task.state_changed",
                "task.recovery_prepared",
            ),
        )

        replacement = self.agent_runtime.ensure_primary_agent(
            self.workspace_id, TabId("tab-replacement"),
            ConversationId("conversation-replacement"),
        )
        assigned = self.assignment.assign(
            task_id,
            replacement.agent.contract.agent_id,
            AttemptId("attempt-recovered-2"),
            ExecutionSessionId("session-recovered-2"),
            lease_ttl_seconds=30,
        )
        self.assertEqual(assigned.task.task.state, TaskState.ASSIGNED)
        self.assertEqual(assigned.lease.lease.fencing_token, lease.fencing_token + 1)
        self.assertNotEqual(assigned.task.task.attempt_id, old_attempt)
        self.assertNotEqual(assigned.task.task.execution_session_id, old_session)

    def test_recovery_waits_for_supervisor_to_release_expired_agent(self):
        task_id, old_agent_id, _, _, lease = self.create_running_task("supervisor-gate")
        self.now = lease.expires_at + timedelta(seconds=1)
        TaskLeaseManager(self.database, clock=lambda: self.now).expire_due()
        with self.assertRaisesRegex(TaskRecoveryBlocked, "Supervisor must reconcile"):
            self.coordinator.prepare(task_id)
        self.assertEqual(
            self.agent_runtime.get_agent(old_agent_id).agent.state,
            AgentState.ACTIVE,
        )

    def test_active_lease_cannot_be_recovered(self):
        task_id, _, _, _, _ = self.create_running_task("active-lease")
        with self.assertRaisesRegex(TaskRecoveryBlocked, "not the expired owner"):
            self.coordinator.prepare(task_id)

    def test_unresolved_side_effect_blocks_automatic_recovery(self):
        task_id, _, attempt_id, _, lease = self.create_running_task("unknown-side-effect")
        with self.database.transaction() as unit_of_work:
            intent = OperationIntent(
                operation_id=OperationId("operation-unknown"),
                task_id=task_id,
                attempt_id=attempt_id,
                idempotency_key="recovery-unknown-operation",
                operation_type="workspace.write",
                request_hash="a" * 64,
            )
            unit_of_work.prepare_operation(
                intent,
                DomainEvent.now(
                    event_type="operation.prepared",
                    sequence=unit_of_work.next_task_event_sequence(task_id),
                    payload={"operation_id": str(intent.operation_id)},
                    workspace_id=self.workspace_id,
                    task_id=task_id,
                ),
                lease_id=lease.lease_id,
                fencing_token=lease.fencing_token,
                lease_now=self.now + timedelta(seconds=2),
            )
        self.expire_and_supervise(task_id, lease)
        with self.assertRaisesRegex(TaskRecoveryBlocked, "reconciliation_required"):
            self.coordinator.prepare(task_id)

    def test_checkpoint_restore_is_never_skipped_by_recovery_preparation(self):
        task_id, _, _, _, lease = self.create_running_task("checkpointed")
        checkpoint_id = CheckpointId("checkpoint-recovery")
        checkpoint_at = self.now + timedelta(seconds=2)
        with self.database.transaction() as unit_of_work:
            current = unit_of_work.get_task(task_id)
            checkpointing = replace(
                current.task,
                state=TaskState.CHECKPOINTING,
                checkpoint_ref=str(checkpoint_id),
                updated_at=checkpoint_at,
            )
            checkpoint = Checkpoint(
                checkpoint_id=checkpoint_id,
                task_id=task_id,
                attempt_id=lease.attempt_id,
                sequence=1,
                state={"cursor": 42},
                created_at=checkpoint_at,
                event_sequence=unit_of_work.next_task_event_sequence(task_id),
            )
            unit_of_work.save_checkpoint(
                checkpoint,
                checkpointing,
                DomainEvent.now(
                    event_type="task.checkpoint_saved",
                    sequence=checkpoint.event_sequence,
                    payload={"checkpoint_id": str(checkpoint_id)},
                    workspace_id=self.workspace_id,
                    task_id=task_id,
                ),
                expected_version=current.version,
                lease_id=lease.lease_id,
                fencing_token=lease.fencing_token,
                lease_now=checkpoint_at,
            )
        self.expire_and_supervise(task_id, lease)
        with self.assertRaisesRegex(TaskRecoveryBlocked, "restore_checkpoint"):
            self.coordinator.prepare(task_id)

    def test_deadline_expiry_blocks_recovery_even_when_lease_expired(self):
        deadline = self.now + timedelta(seconds=20)
        task_id, _, _, _, lease = self.create_running_task(
            "deadline-expired", deadline=deadline,
        )
        self.now = deadline + timedelta(seconds=1)
        TaskLeaseManager(self.database, clock=lambda: self.now).expire_due()
        with self.database.transaction() as unit_of_work:
            events = unit_of_work.events.list_for_task(
                unit_of_work.connection, task_id,
            )
        expiry_event = next(item for item in events if item.event_type == "task.lease_expired")
        self.supervisor.handle_event(expiry_event.event_id)
        with self.assertRaisesRegex(TaskRecoveryBlocked, "deadline has expired"):
            self.coordinator.prepare(task_id)


    def test_dormant_agent_without_supervisor_decision_cannot_be_recovered(self):
        from age_new.domain.agents import AgentTransitionCause

        task_id, old_agent_id, _, _, lease = self.create_running_task(
            "dormant-without-supervisor",
        )
        self.now = lease.expires_at + timedelta(seconds=1)
        TaskLeaseManager(self.database, clock=lambda: self.now).expire_due()
        with self.database.transaction() as unit_of_work:
            events = unit_of_work.events.list_for_task(
                unit_of_work.connection, task_id,
            )
            expiry_event = next(
                item for item in events if item.event_type == "task.lease_expired"
            )
            current_agent = unit_of_work.get_agent(old_agent_id)
            cause = AgentTransitionCause.TASK_LEASE_EXPIRED
            dormant = current_agent.agent.transition(
                AgentState.DORMANT,
                cause=cause,
                at=self.now,
                task_id=task_id,
            )
            agent_event = DomainEvent.now(
                event_type="agent.state_changed",
                sequence=unit_of_work.next_task_event_sequence(task_id),
                payload={
                    "state": dormant.state.value,
                    "version": dormant.version,
                    "cause": cause.value,
                },
                workspace_id=self.workspace_id,
                tab_id=dormant.contract.tab_id,
                conversation_id=dormant.contract.conversation_id,
                task_id=task_id,
                agent_id=old_agent_id,
                causation_id=expiry_event.event_id,
            )
            unit_of_work.update_agent(
                dormant,
                agent_event,
                expected_version=current_agent.version,
                cause=cause,
                task_id=task_id,
            )

        with self.assertRaisesRegex(
            TaskRecoveryBlocked,
            "Supervisor must consume the durable lease-expiry event",
        ):
            self.coordinator.prepare(task_id)

        self.assertEqual(
            self.agent_runtime.get_agent(old_agent_id).agent.state,
            AgentState.DORMANT,
        )
        with self.database.transaction() as unit_of_work:
            current = unit_of_work.get_task(task_id)
        self.assertEqual(current.task.state, TaskState.RUNNING)


if __name__ == "__main__":
    unittest.main()
