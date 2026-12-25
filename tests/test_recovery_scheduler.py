import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

from age_new.agent_runtime import AgentRuntime
from age_new.domain import (
    AcceptanceCriterion, AgentId, AttemptId, CriterionVerification,
    ConversationId, DomainEvent, ExecutionSessionId, OperationId,
    Task, TaskContract, TaskId, TaskState, TabId, VerificationStatus,
    WorkflowId, WorkspaceId,
)
from age_new.persistence import (
    OperationIntent, RecoveryBlocker, RecoveryDisposition,
    RecoveryScheduler, SQLiteDatabase,
)
from age_new.task_leases import TaskLeaseManager


class RecoverySchedulerTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.database = SQLiteDatabase(Path(self.temp_dir.name) / "scheduler.sqlite3")
        self.database.initialize()
        self.workspace_id = WorkspaceId("workspace-1")
        self.workflow_id = WorkflowId("workflow-1")
        self.now = datetime.now(timezone.utc)
        self.scheduler = RecoveryScheduler()

    def tearDown(self):
        self.temp_dir.cleanup()

    def make_task(
        self, task_id, *, state=TaskState.READY, dependencies=(),
        deadline=None, assigned_agent_id=None, attempt_id=None, session_id=None,
    ):
        kwargs = {}
        if state is TaskState.SUCCEEDED:
            kwargs["verifications"] = (
                CriterionVerification(
                    "required", VerificationStatus.PASSED,
                    ("evidence:verified",), "independent-verifier", self.now,
                ),
            )
            kwargs["side_effects_reconciled"] = True
        return Task(
            TaskContract(
                task_id=TaskId(task_id),
                workspace_id=self.workspace_id,
                goal=f"Task {task_id}",
                scope="Recovery scheduler tests",
                acceptance_criteria=(
                    AcceptanceCriterion("required", "Task completes", ("test",)),
                ),
                deadline=deadline,
            ),
            state=state,
            workflow_id=self.workflow_id,
            dependencies=tuple(TaskId(item) for item in dependencies),
            assigned_agent_id=assigned_agent_id,
            attempt_id=attempt_id or AttemptId(f"attempt-{task_id}"),
            execution_session_id=session_id,
            **kwargs,
        )

    def persist(self, *tasks):
        paths = {
            TaskState.CREATED: (),
            TaskState.PLANNED: (TaskState.PLANNED,),
            TaskState.READY: (TaskState.PLANNED, TaskState.READY),
            TaskState.ASSIGNED: (
                TaskState.PLANNED, TaskState.READY, TaskState.QUEUED, TaskState.ASSIGNED,
            ),
            TaskState.RUNNING: (
                TaskState.PLANNED, TaskState.READY, TaskState.QUEUED,
                TaskState.ASSIGNED, TaskState.RUNNING,
            ),
            TaskState.FAILED: (
                TaskState.PLANNED, TaskState.READY, TaskState.QUEUED,
                TaskState.ASSIGNED, TaskState.RUNNING, TaskState.FAILED,
            ),
            TaskState.SUCCEEDED: (
                TaskState.PLANNED, TaskState.READY, TaskState.QUEUED,
                TaskState.ASSIGNED, TaskState.RUNNING, TaskState.SUCCEEDED,
            ),
        }
        with self.database.transaction() as unit_of_work:
            for requested in tasks:
                task = replace(requested, state=TaskState.CREATED)
                unit_of_work.create_task(
                    task,
                    DomainEvent.now(
                        event_type="task.created", sequence=1,
                        payload={"state": task.state.value},
                        task_id=task.contract.task_id,
                        workspace_id=self.workspace_id,
                    ),
                )
                version = 1
                for next_state in paths[requested.state]:
                    if next_state is TaskState.ASSIGNED and requested.assigned_agent_id is not None:
                        task = replace(
                            task,
                            assigned_agent_id=requested.assigned_agent_id,
                            attempt_id=requested.attempt_id,
                            execution_session_id=requested.execution_session_id,
                        )
                    task = task.transition(next_state)
                    version += 1
                    unit_of_work.update_task(
                        task,
                        DomainEvent.now(
                            event_type="task.state_changed", sequence=version,
                            payload={"state": task.state.value},
                            task_id=task.contract.task_id,
                            workspace_id=self.workspace_id,
                        ),
                        expected_version=version - 1,
                    )

    def test_ready_tasks_are_returned_in_deterministic_topological_order(self):
        first = self.make_task("first")
        second = self.make_task("second")
        child = self.make_task("child", dependencies=("first", "second"))
        self.persist(first, second, child)
        schedule = self.scheduler.inspect(
            self.database, self.workspace_id, self.workflow_id, as_of=self.now,
        )
        self.assertEqual(
            tuple(item.task_id for item in schedule.candidates),
            (TaskId("first"), TaskId("second")),
        )
        self.assertEqual(
            tuple(item.task_id for item in schedule.deferred),
            (TaskId("child"),),
        )
        self.assertEqual(
            schedule.deferred[0].blocker, RecoveryBlocker.WAITING_DEPENDENCIES,
        )
        self.assertTrue(all(
            item.disposition is RecoveryDisposition.RESTART_SAFE_BOUNDARY
            for item in schedule.candidates
        ))

    def test_unsucceeded_dependencies_defer_recovery(self):
        parent = self.make_task("parent", state=TaskState.RUNNING)
        child = self.make_task("child", dependencies=("parent",))
        self.persist(parent, child)
        schedule = self.scheduler.inspect(
            self.database, self.workspace_id, self.workflow_id, as_of=self.now,
        )
        self.assertEqual(
            tuple(item.task_id for item in schedule.candidates),
            (TaskId("parent"),),
        )
        deferred = {item.task_id: item.blocker for item in schedule.deferred}
        self.assertEqual(deferred[TaskId("child")], RecoveryBlocker.WAITING_DEPENDENCIES)

    def test_failed_dependency_blocks_descendant(self):
        failed = self.make_task("failed", state=TaskState.FAILED)
        child = self.make_task("child", dependencies=("failed",))
        self.persist(failed, child)
        schedule = self.scheduler.inspect(
            self.database, self.workspace_id, self.workflow_id, as_of=self.now,
        )
        deferred = {item.task_id: item.blocker for item in schedule.deferred}
        self.assertEqual(deferred[TaskId("child")], RecoveryBlocker.FAILED_DEPENDENCY)

    def test_unexpired_lease_prevents_duplicate_recovery_dispatch(self):
        agent_runtime = AgentRuntime(self.database)
        agent = agent_runtime.ensure_primary_agent(
            self.workspace_id, TabId("tab-1"), ConversationId("conversation-1"),
        )
        agent_id = agent.agent.contract.agent_id
        attempt_id = AttemptId("attempt-1")
        session_id = ExecutionSessionId("session-1")
        task = self.make_task(
            "leased", state=TaskState.ASSIGNED, assigned_agent_id=agent_id,
            attempt_id=attempt_id, session_id=session_id,
        )
        self.persist(task)
        agent_runtime.activate_for_task(agent_id, task.contract.task_id)
        manager = TaskLeaseManager(self.database, clock=lambda: self.now)
        lease = manager.acquire(
            task.contract.task_id, agent_id, attempt_id, session_id,
            ttl_seconds=30,
        ).lease
        schedule = self.scheduler.inspect(
            self.database, self.workspace_id, self.workflow_id, as_of=self.now,
        )
        self.assertEqual(schedule.candidates, ())
        self.assertEqual(schedule.deferred[0].blocker, RecoveryBlocker.ACTIVE_LEASE)
        self.assertEqual(lease.expires_at, self.now + timedelta(seconds=30))

    def test_expired_lease_allows_recovery_candidate(self):
        agent_runtime = AgentRuntime(self.database)
        agent = agent_runtime.ensure_primary_agent(
            self.workspace_id, TabId("tab-1"), ConversationId("conversation-1"),
        )
        agent_id = agent.agent.contract.agent_id
        attempt_id = AttemptId("attempt-2")
        session_id = ExecutionSessionId("session-2")
        task = self.make_task(
            "expired", state=TaskState.ASSIGNED, assigned_agent_id=agent_id,
            attempt_id=attempt_id, session_id=session_id,
        )
        self.persist(task)
        agent_runtime.activate_for_task(agent_id, task.contract.task_id)
        lease_clock = [self.now]
        manager = TaskLeaseManager(self.database, clock=lambda: lease_clock[0])
        manager.acquire(task.contract.task_id, agent_id, attempt_id, session_id, ttl_seconds=2)
        lease_clock[0] += timedelta(seconds=3)
        schedule = self.scheduler.inspect(
            self.database, self.workspace_id, self.workflow_id, as_of=lease_clock[0],
        )
        self.assertEqual(len(schedule.candidates), 1)
        self.assertEqual(schedule.candidates[0].task_id, task.contract.task_id)
        self.assertEqual(
            schedule.candidates[0].disposition, RecoveryDisposition.REASSIGN_REQUIRED,
        )

    def test_expired_deadline_is_never_scheduled(self):
        task = self.make_task(
            "deadline", deadline=self.now - timedelta(seconds=1),
        )
        self.persist(task)
        schedule = self.scheduler.inspect(
            self.database, self.workspace_id, self.workflow_id, as_of=self.now,
        )
        self.assertEqual(schedule.candidates, ())
        self.assertEqual(schedule.deferred[0].blocker, RecoveryBlocker.DEADLINE_EXPIRED)

    def test_unresolved_side_effect_requires_reconciliation(self):
        task = self.make_task("side-effect", state=TaskState.RUNNING)
        self.persist(task)
        intent = OperationIntent(
            operation_id=OperationId("operation-1"),
            task_id=task.contract.task_id,
            attempt_id=task.attempt_id,
            idempotency_key="recovery-unknown",
            operation_type="workspace.write",
            request_hash="a" * 64,
        )
        with self.database.transaction() as unit_of_work:
            unit_of_work.prepare_operation(
                intent,
                DomainEvent.now(
                    event_type="operation.prepared",
                    sequence=unit_of_work.next_task_event_sequence(task.contract.task_id),
                    payload={"operation_id": str(intent.operation_id)},
                    task_id=task.contract.task_id,
                    workspace_id=self.workspace_id,
                ),
            )
        schedule = self.scheduler.inspect(
            self.database, self.workspace_id, self.workflow_id, as_of=self.now,
        )
        self.assertEqual(schedule.candidates, ())
        self.assertEqual(
            schedule.deferred[0].blocker, RecoveryBlocker.RECONCILIATION_REQUIRED,
        )

    def test_terminal_tasks_are_reported_separately(self):
        task = self.make_task("done", state=TaskState.SUCCEEDED)
        self.persist(task)
        schedule = self.scheduler.inspect(
            self.database, self.workspace_id, self.workflow_id, as_of=self.now,
        )
        self.assertEqual(schedule.terminal_task_ids, (task.contract.task_id,))
        self.assertEqual(schedule.candidates, ())


if __name__ == "__main__":
    unittest.main()
