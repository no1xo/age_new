import tempfile
import unittest
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

from age_new.agent_runtime import AgentRuntime
from age_new.domain import (
    AcceptanceCriterion, AgentId, AgentState, AttemptId, ConversationId,
    DomainEvent, ExecutionSessionId, LeaseStatus, Task, TaskContract, TaskId,
    CheckpointId, OperationId, TaskState, TabId, WorkspaceId,
)
from age_new.persistence import Checkpoint, OperationIntent, OperationStatus, SQLiteDatabase
from age_new.task_leases import (
    StaleTaskLease, TaskDeadlineExceeded, TaskLeaseExpired,
    TaskLeaseHeld, TaskLeaseManager, TaskLeaseOwnershipError,
)


class FakeClock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += timedelta(seconds=seconds)


class TaskLeaseManagerTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.database = SQLiteDatabase(Path(self.temp_dir.name) / "leases.sqlite3")
        self.database.initialize()
        self.now = datetime.now(timezone.utc)
        self.clock = FakeClock(self.now + timedelta(seconds=10))
        self.manager = TaskLeaseManager(
            self.database, clock=self.clock, max_ttl_seconds=120,
        )
        self.workspace_id = WorkspaceId("workspace-1")
        self.tab_id = TabId("tab-1")
        self.conversation_id = ConversationId("conversation-1")
        self.agent_runtime = AgentRuntime(self.database)
        self.agent = self.agent_runtime.ensure_primary_agent(
            self.workspace_id, self.tab_id, self.conversation_id,
        )
        self.agent = self.agent_runtime.get_agent(self.agent.agent.contract.agent_id)
        self.task_id = TaskId("task-1")
        self.attempt_id = AttemptId("attempt-1")
        self.session_id = ExecutionSessionId("session-1")
        deadline = None
        if self._testMethodName == "test_acquire_lease_expiry_is_capped_at_task_deadline":
            deadline = self.clock.now + timedelta(seconds=5)
        elif self._testMethodName in {
            "test_heartbeat_caps_renewal_at_task_deadline",
            "test_heartbeat_rejects_required_expiry_after_task_deadline_without_mutation",
            "test_heartbeat_rejects_deadline_elapsed_while_waiting_for_writer_lock",
        }:
            deadline = self.clock.now + timedelta(seconds=12)
        elif self._testMethodName in {
            "test_acquire_rejects_deadline_elapsed_while_waiting_for_writer_lock",
            "test_validate_rejects_deadline_elapsed_while_waiting_for_writer_lock",
        }:
            deadline = self.clock.now + timedelta(seconds=2)
        self._create_assigned_task(deadline=deadline)
        self.agent_runtime.activate_for_task(self.agent.agent.contract.agent_id, self.task_id)

    def tearDown(self):
        self.temp_dir.cleanup()

    @contextmanager
    def advance_clock_after_transaction_lock(self, seconds):
        original = self.database.transaction

        @contextmanager
        def delayed_transaction():
            with original() as unit_of_work:
                self.clock.advance(seconds)
                yield unit_of_work

        self.database.transaction = delayed_transaction
        try:
            yield
        finally:
            self.database.transaction = original

    def _create_assigned_task(self, *, deadline=None, assigned_agent_id=None):
        task = Task(
            TaskContract(
                task_id=self.task_id,
                workspace_id=self.workspace_id,
                goal="Execute leased task",
                scope="Task lease tests",
                acceptance_criteria=(
                    AcceptanceCriterion("complete", "Complete task", ("test",)),
                ),
                deadline=deadline,
            ),
            assigned_agent_id=assigned_agent_id or self.agent.agent.contract.agent_id,
            attempt_id=self.attempt_id,
            execution_session_id=self.session_id,
        )
        with self.database.transaction() as unit_of_work:
            unit_of_work.create_task(
                task,
                DomainEvent.now(
                    event_type="task.created", sequence=1,
                    payload={"state": task.state.value},
                    task_id=self.task_id, workspace_id=self.workspace_id,
                ),
            )
            current = task
            for sequence, state in enumerate((
                TaskState.PLANNED, TaskState.READY, TaskState.QUEUED, TaskState.ASSIGNED,
            ), start=2):
                current = current.transition(
                    state, at=self.now + timedelta(seconds=sequence),
                )
                unit_of_work.update_task(
                    current,
                    DomainEvent.now(
                        event_type="task.state_changed", sequence=sequence,
                        payload={"state": current.state.value},
                        task_id=self.task_id, workspace_id=self.workspace_id,
                    ),
                    expected_version=sequence - 1,
                )

    def acquire(self, *, ttl_seconds=30):
        return self.manager.acquire(
            self.task_id, self.agent.agent.contract.agent_id,
            self.attempt_id, self.session_id, ttl_seconds=ttl_seconds,
        )

    def test_acquire_rejects_deadline_elapsed_while_waiting_for_writer_lock(self):
        with self.advance_clock_after_transaction_lock(3):
            with self.assertRaises(TaskDeadlineExceeded):
                self.acquire(ttl_seconds=30)
        with self.database.transaction() as unit_of_work:
            leases = unit_of_work.connection.execute(
                "SELECT COUNT(*) AS count FROM task_leases WHERE task_id = ?",
                (str(self.task_id),),
            ).fetchone()["count"]
        self.assertEqual(leases, 0)

    def test_validate_rejects_deadline_elapsed_while_waiting_for_writer_lock(self):
        lease = self.acquire(ttl_seconds=30).lease
        with self.advance_clock_after_transaction_lock(3):
            with self.assertRaises(TaskDeadlineExceeded):
                self.manager.validate(lease.lease_id, lease.fencing_token)

    def test_heartbeat_rejects_deadline_elapsed_while_waiting_for_writer_lock(self):
        lease = self.acquire(ttl_seconds=30).lease
        with self.database.transaction() as unit_of_work:
            before = unit_of_work.get_task_lease(lease.lease_id)
        with self.advance_clock_after_transaction_lock(13):
            with self.assertRaises(TaskDeadlineExceeded):
                self.manager.heartbeat(
                    lease.lease_id, lease.fencing_token, ttl_seconds=30,
                )
        with self.database.transaction() as unit_of_work:
            after = unit_of_work.get_task_lease(lease.lease_id)
        self.assertEqual(after.version, before.version)
        self.assertEqual(after.lease.expires_at, before.lease.expires_at)

    def test_acquire_enforces_single_active_lease_and_fencing_token(self):
        first = self.acquire()
        self.assertEqual(first.lease.fencing_token, 1)
        self.assertEqual(first.lease.status, LeaseStatus.ACTIVE)
        with self.assertRaises(TaskLeaseHeld):
            self.acquire()
        self.assertEqual(self.manager.validate(
            first.lease.lease_id, first.lease.fencing_token,
        ).lease.lease_id, first.lease.lease_id)

    def test_acquire_lease_expiry_is_capped_at_task_deadline(self):
        deadline = self.clock.now + timedelta(seconds=5)
        lease = self.acquire(ttl_seconds=30).lease
        self.assertEqual(lease.expires_at, deadline)

    def test_heartbeat_caps_renewal_at_task_deadline(self):
        lease = self.acquire(ttl_seconds=20).lease
        self.clock.advance(5)
        deadline = self.clock.now + timedelta(seconds=7)
        renewed = self.manager.heartbeat(
            lease.lease_id, lease.fencing_token, ttl_seconds=40,
        )
        self.assertEqual(renewed.lease.expires_at, deadline)

    def test_heartbeat_rejects_required_expiry_after_task_deadline_without_mutation(self):
        lease = self.acquire(ttl_seconds=20).lease
        self.clock.advance(5)
        deadline = self.clock.now + timedelta(seconds=7)
        before = self.manager.validate(lease.lease_id, lease.fencing_token)
        with self.assertRaisesRegex(ValueError, "required_until"):
            self.manager.heartbeat(
                lease.lease_id,
                lease.fencing_token,
                ttl_seconds=40,
                required_until=deadline + timedelta(seconds=1),
            )
        after = self.manager.validate(lease.lease_id, lease.fencing_token)
        self.assertEqual(after.version, before.version)
        self.assertEqual(after.lease.expires_at, before.lease.expires_at)

    def test_heartbeat_renews_expiry_without_changing_fencing_token(self):
        lease = self.acquire(ttl_seconds=20).lease
        old_expiry = lease.expires_at
        self.clock.advance(5)
        renewed = self.manager.heartbeat(
            lease.lease_id, lease.fencing_token, ttl_seconds=40,
        )
        self.assertEqual(renewed.lease.fencing_token, lease.fencing_token)
        self.assertEqual(renewed.lease.version, 2)
        self.assertGreater(renewed.lease.expires_at, old_expiry)

    def test_heartbeat_rejects_required_expiry_before_persisting_lease_extension(self):
        lease = self.acquire(ttl_seconds=20).lease
        before = self.manager.validate(lease.lease_id, lease.fencing_token)
        with self.assertRaisesRegex(ValueError, "expire before required_until"):
            self.manager.heartbeat(
                lease.lease_id,
                lease.fencing_token,
                ttl_seconds=40,
                required_until=self.clock.now + timedelta(seconds=41),
            )
        after = self.manager.validate(lease.lease_id, lease.fencing_token)
        self.assertEqual(after.lease.version, before.lease.version)
        self.assertEqual(after.lease.expires_at, before.lease.expires_at)

    def test_expired_lease_is_replaced_with_higher_fencing_token(self):
        first = self.acquire(ttl_seconds=5).lease
        self.clock.advance(6)
        second = self.acquire(ttl_seconds=20).lease
        self.assertEqual(second.fencing_token, first.fencing_token + 1)
        with self.assertRaises(StaleTaskLease):
            self.manager.validate(first.lease_id, first.fencing_token)
        self.assertEqual(self.manager.validate(
            second.lease_id, second.fencing_token,
        ).lease.status, LeaseStatus.ACTIVE)

    def test_release_is_idempotent_and_invalidates_validation(self):
        lease = self.acquire().lease
        released = self.manager.release(lease.lease_id, lease.fencing_token)
        self.assertEqual(released.lease.status, LeaseStatus.RELEASED)
        self.assertEqual(
            self.manager.release(lease.lease_id, lease.fencing_token).lease.status,
            LeaseStatus.RELEASED,
        )
        with self.assertRaises(StaleTaskLease):
            self.manager.validate(lease.lease_id, lease.fencing_token)

    def test_wrong_attempt_or_execution_session_cannot_acquire_lease(self):
        with self.assertRaises(TaskLeaseOwnershipError):
            self.manager.acquire(
                self.task_id, self.agent.agent.contract.agent_id,
                AttemptId("other-attempt"), self.session_id,
            )
        with self.assertRaises(TaskLeaseOwnershipError):
            self.manager.acquire(
                self.task_id, self.agent.agent.contract.agent_id,
                self.attempt_id, ExecutionSessionId("other-session"),
            )

    def test_task_deadline_blocks_lease_acquisition(self):
        # A separate task with a deadline already in the past is created in its own fixture.
        other_id = TaskId("expired-task")
        expired_task = Task(
            TaskContract(
                task_id=other_id, workspace_id=self.workspace_id,
                goal="Expired", scope="Deadline test",
                acceptance_criteria=(
                    AcceptanceCriterion("complete", "Complete", ("test",)),
                ),
                deadline=self.clock.now - timedelta(seconds=1),
            ),
            assigned_agent_id=self.agent.agent.contract.agent_id,
            attempt_id=AttemptId("expired-attempt"),
            execution_session_id=ExecutionSessionId("expired-session"),
        )
        with self.database.transaction() as unit_of_work:
            unit_of_work.create_task(
                expired_task,
                DomainEvent.now(
                    event_type="task.created", sequence=1, payload={"state": "Created"},
                    task_id=other_id, workspace_id=self.workspace_id,
                ),
            )
            current = expired_task
            for sequence, state in enumerate((
                TaskState.PLANNED, TaskState.READY, TaskState.QUEUED, TaskState.ASSIGNED,
            ), start=2):
                current = current.transition(state, at=self.now + timedelta(seconds=sequence))
                unit_of_work.update_task(
                    current,
                    DomainEvent.now(
                        event_type="task.state_changed", sequence=sequence,
                        payload={"state": current.state.value},
                        task_id=other_id, workspace_id=self.workspace_id,
                    ),
                    expected_version=sequence - 1,
                )
        with self.assertRaises(TaskDeadlineExceeded):
            self.manager.acquire(
                other_id, self.agent.agent.contract.agent_id,
                AttemptId("expired-attempt"), ExecutionSessionId("expired-session"),
            )

    def test_assigned_task_cannot_enter_execution_without_a_valid_fence(self):
        lease = self.acquire().lease
        with self.database.transaction() as unit_of_work:
            task = unit_of_work.get_task(self.task_id).task
            running = task.transition(
                TaskState.RUNNING, at=self.clock.now + timedelta(seconds=1),
            )
            event = DomainEvent.now(
                event_type="task.state_changed", sequence=8,
                payload={"state": running.state.value},
                task_id=self.task_id, workspace_id=self.workspace_id,
            )
            with self.assertRaisesRegex(ValueError, "requires a valid lease"):
                unit_of_work.update_task(
                    running, event, expected_version=5,
                    lease_now=self.clock.now + timedelta(seconds=1),
                )
        with self.database.transaction() as unit_of_work:
            task = unit_of_work.get_task(self.task_id).task
            running = task.transition(
                TaskState.RUNNING, at=self.clock.now + timedelta(seconds=1),
            )
            event = DomainEvent.now(
                event_type="task.state_changed", sequence=8,
                payload={"state": running.state.value},
                task_id=self.task_id, workspace_id=self.workspace_id,
            )
            unit_of_work.update_task(
                running, event, expected_version=5,
                lease_id=lease.lease_id, fencing_token=lease.fencing_token,
                lease_now=self.clock.now + timedelta(seconds=1),
            )
        self.assertEqual(
            self.manager.validate(lease.lease_id, lease.fencing_token).lease.status,
            LeaseStatus.ACTIVE,
        )

    def test_side_effect_operation_requires_current_task_fence(self):
        lease = self.acquire().lease
        intent = OperationIntent(
            operation_id=OperationId("operation-1"),
            task_id=self.task_id,
            attempt_id=self.attempt_id,
            idempotency_key="task-lease-op-1",
            operation_type="external.write",
            request_hash="a" * 64,
        )
        prepared_event = DomainEvent.now(
            event_type="operation.prepared", sequence=8,
            payload={"operation_id": "operation-1"},
            task_id=self.task_id, workspace_id=self.workspace_id,
        )
        with self.assertRaisesRegex(ValueError, "requires a valid lease"):
            with self.database.transaction() as unit_of_work:
                unit_of_work.prepare_operation(intent, prepared_event)
        with self.database.transaction() as unit_of_work:
            operation, created = unit_of_work.prepare_operation(
                intent, prepared_event,
                lease_id=lease.lease_id, fencing_token=lease.fencing_token,
                lease_now=self.clock.now,
            )
        self.assertTrue(created)
        self.assertEqual(operation.status, OperationStatus.PREPARED)

        completed_event = DomainEvent.now(
            event_type="operation.succeeded", sequence=9,
            payload={"operation_id": "operation-1"},
            task_id=self.task_id, workspace_id=self.workspace_id,
        )
        with self.database.transaction() as unit_of_work:
            completed, changed = unit_of_work.complete_operation(
                operation.operation_id, OperationStatus.SUCCEEDED, completed_event,
                lease_id=lease.lease_id, fencing_token=lease.fencing_token,
                lease_now=self.clock.now,
            )
        self.assertTrue(changed)
        self.assertEqual(completed.status, OperationStatus.SUCCEEDED)

    def test_checkpoint_commit_requires_current_task_fence(self):
        lease = self.acquire().lease
        with self.database.transaction() as unit_of_work:
            task = unit_of_work.get_task(self.task_id).task
            running = task.transition(
                TaskState.RUNNING, at=self.clock.now + timedelta(seconds=1),
            )
            unit_of_work.update_task(
                running,
                DomainEvent.now(
                    event_type="task.state_changed", sequence=8,
                    payload={"state": running.state.value},
                    task_id=self.task_id, workspace_id=self.workspace_id,
                ),
                expected_version=5,
                lease_id=lease.lease_id, fencing_token=lease.fencing_token,
                lease_now=self.clock.now + timedelta(seconds=1),
            )
        checkpoint_id = CheckpointId("checkpoint-1")
        checkpointing = replace(
            running, state=TaskState.CHECKPOINTING,
            checkpoint_ref=str(checkpoint_id),
            updated_at=self.clock.now + timedelta(seconds=2),
        )
        checkpoint = Checkpoint(
            checkpoint_id=checkpoint_id,
            task_id=self.task_id,
            attempt_id=self.attempt_id,
            sequence=1,
            state={"cursor": 1},
            created_at=self.clock.now + timedelta(seconds=2),
            event_sequence=9,
        )
        checkpoint_event = DomainEvent.now(
            event_type="task.checkpoint_saved", sequence=9,
            payload={"checkpoint_id": str(checkpoint_id)},
            task_id=self.task_id, workspace_id=self.workspace_id,
        )
        with self.assertRaisesRegex(ValueError, "requires a valid lease"):
            with self.database.transaction() as unit_of_work:
                unit_of_work.save_checkpoint(
                    checkpoint, checkpointing, checkpoint_event,
                    expected_version=6,
                )
        with self.database.transaction() as unit_of_work:
            record = unit_of_work.save_checkpoint(
                checkpoint, checkpointing, checkpoint_event,
                expected_version=6,
                lease_id=lease.lease_id, fencing_token=lease.fencing_token,
                lease_now=self.clock.now + timedelta(seconds=2),
            )
        self.assertEqual(record.task.state, TaskState.CHECKPOINTING)
        with self.database.transaction() as unit_of_work:
            restored = unit_of_work.get_checkpoint(checkpoint_id)
        self.assertEqual(restored, checkpoint)

    def test_task_waiting_transition_revokes_active_lease(self):
        lease = self.acquire().lease
        with self.database.transaction() as unit_of_work:
            task = unit_of_work.get_task(self.task_id).task
            running = task.transition(
                TaskState.RUNNING, at=self.clock.now + timedelta(seconds=1),
            )
            unit_of_work.update_task(
                running,
                DomainEvent.now(
                    event_type="task.state_changed", sequence=8,
                    payload={"state": running.state.value},
                    task_id=self.task_id, workspace_id=self.workspace_id,
                ),
                expected_version=5,
                lease_id=lease.lease_id, fencing_token=lease.fencing_token,
                lease_now=self.clock.now + timedelta(seconds=1),
            )
            waiting = running.transition(
                TaskState.WAITING_USER, at=self.clock.now + timedelta(seconds=2),
            )
            unit_of_work.update_task(
                waiting,
                DomainEvent.now(
                    event_type="task.state_changed", sequence=9,
                    payload={"state": waiting.state.value},
                    task_id=self.task_id, workspace_id=self.workspace_id,
                ),
                expected_version=6,
                lease_id=lease.lease_id, fencing_token=lease.fencing_token,
                lease_now=self.clock.now + timedelta(seconds=2),
            )
        with self.assertRaises(StaleTaskLease):
            self.manager.validate(lease.lease_id, lease.fencing_token)

    def test_expired_heartbeat_cannot_resurrect_lease(self):
        lease = self.acquire(ttl_seconds=2).lease
        self.clock.advance(3)
        with self.assertRaises(TaskLeaseExpired):
            self.manager.heartbeat(lease.lease_id, lease.fencing_token, ttl_seconds=30)
        with self.assertRaises(TaskLeaseExpired):
            self.manager.validate(lease.lease_id, lease.fencing_token)


    def test_expire_due_closes_only_expired_leases_and_emits_outbox_event(self):
        lease = self.acquire(ttl_seconds=2).lease
        self.clock.advance(3)
        expired = self.manager.expire_due(
            limit=1, outbox_destinations=("task-supervisor",),
        )
        self.assertEqual(len(expired), 1)
        self.assertEqual(expired[0].lease.lease_id, lease.lease_id)
        self.assertEqual(expired[0].lease.status, LeaseStatus.EXPIRED)
        with self.database.transaction() as unit_of_work:
            events = unit_of_work.events.list_for_task(
                unit_of_work.connection, self.task_id,
            )
            outbox = unit_of_work.connection.execute(
                "SELECT status FROM outbox WHERE event_id = ? AND destination = ?",
                (str(events[-1].event_id), "task-supervisor"),
            ).fetchone()
        self.assertEqual(events[-1].event_type, "task.lease_expired")
        self.assertEqual(outbox["status"], "pending")
        with self.assertRaises(StaleTaskLease):
            self.manager.validate(lease.lease_id, lease.fencing_token)
        self.assertEqual(self.manager.expire_due(), ())

    def test_expire_due_does_not_expire_unexpired_lease(self):
        lease = self.acquire(ttl_seconds=30).lease
        self.assertEqual(self.manager.expire_due(), ())
        self.assertEqual(
            self.manager.validate(lease.lease_id, lease.fencing_token).lease.status,
            LeaseStatus.ACTIVE,
        )

    def test_expire_due_batch_limit_is_bounded(self):
        for invalid in (0, -1, 1001, True, 1.5):
            with self.subTest(limit=invalid):
                with self.assertRaises(ValueError):
                    self.manager.expire_due(limit=invalid)

if __name__ == "__main__":
    unittest.main()
