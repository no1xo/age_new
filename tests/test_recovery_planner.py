import hashlib
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

from age_new.domain import (
    AcceptanceCriterion,
    AttemptId,
    CheckpointId,
    DomainEvent,
    OperationId,
    Task,
    TaskContract,
    TaskId,
    TaskState,
    WorkspaceId,
)
from age_new.persistence import (
    Checkpoint,
    OperationIntent,
    OperationStatus,
    RecoveryDisposition,
    RecoveryPlanner,
    SQLiteDatabase,
)


class RecoveryPlannerTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.database = SQLiteDatabase(Path(self.temp_dir.name) / "recovery-plan.sqlite3")
        self.database.initialize()
        self.planner = RecoveryPlanner()

    def tearDown(self):
        self.temp_dir.cleanup()

    def make_task(self, state=TaskState.CREATED):
        return Task(
            contract=TaskContract(
                task_id=TaskId.new(),
                workspace_id=WorkspaceId.new(),
                goal="Test conservative recovery planning",
                scope="Task recovery",
                acceptance_criteria=(
                    AcceptanceCriterion("required", "No unsafe replay", ("unit_test",)),
                ),
            ),
            state=state,
            attempt_id=AttemptId.new(),
        )

    @staticmethod
    def event(task, event_type, sequence):
        return DomainEvent.now(
            event_type=event_type,
            sequence=sequence,
            payload={"state": task.state.value},
            task_id=task.contract.task_id,
            workspace_id=task.contract.workspace_id,
        )

    def create_task(self, task):
        with self.database.transaction() as unit_of_work:
            unit_of_work.create_task(task, self.event(task, "task.created", 1))
        return task, 1

    def update_task(self, task, version, state, event_type=None):
        updated = task.transition(state)
        with self.database.transaction() as unit_of_work:
            record = unit_of_work.update_task(
                updated,
                self.event(updated, event_type or f"task.{state.value.lower()}", version + 1),
                expected_version=version,
            )
        return updated, record.version

    def advance_to(self, task, target):
        task, version = self.create_task(task)
        path = [
            TaskState.PLANNED,
            TaskState.READY,
            TaskState.QUEUED,
            TaskState.ASSIGNED,
            TaskState.RUNNING,
        ]
        if target is TaskState.CHECKPOINTING:
            path.append(TaskState.CHECKPOINTING)
        for state in path:
            task, version = self.update_task(task, version, state)
            if state is target:
                break
        return task, version

    def prepare_operation(self, task, sequence=2, created_at=None):
        intent = OperationIntent(
            operation_id=OperationId.new(),
            task_id=task.contract.task_id,
            attempt_id=task.attempt_id,
            idempotency_key="recovery-op-1",
            operation_type="workspace.write",
            request_hash=hashlib.sha256(b"write payload").hexdigest(),
            created_at=created_at or datetime.now(timezone.utc),
        )
        event = self.event(task, "operation.prepared", sequence)
        with self.database.transaction() as unit_of_work:
            record, _ = unit_of_work.prepare_operation(intent, event)
        return record

    def save_checkpoint(self, task, version, created_at=None):
        checkpoint = Checkpoint(
            checkpoint_id=CheckpointId.new(),
            task_id=task.contract.task_id,
            attempt_id=task.attempt_id,
            sequence=1,
            state={"safe_cursor": "step-4"},
            created_at=created_at or datetime.now(timezone.utc),
            event_sequence=version + 1,
        )
        updated = replace(
            task,
            checkpoint_ref=str(checkpoint.checkpoint_id),
            updated_at=datetime.now(timezone.utc),
        )
        with self.database.transaction() as unit_of_work:
            unit_of_work.save_checkpoint(
                checkpoint,
                updated,
                self.event(updated, "task.checkpointed", version + 1),
                expected_version=version,
            )
        return checkpoint

    def test_running_task_with_checkpoint_can_restore_when_no_later_operation_exists(self):
        task, version = self.advance_to(self.make_task(), TaskState.CHECKPOINTING)
        checkpoint = self.save_checkpoint(task, version)
        plan = self.planner.inspect(self.database, task.contract.task_id)
        self.assertEqual(plan.disposition, RecoveryDisposition.RESTORE_CHECKPOINT)
        self.assertEqual(plan.checkpoint_id, checkpoint.checkpoint_id)
        self.assertTrue(plan.may_resume_after_prerequisites)

    def test_running_task_without_checkpoint_or_operations_can_restart_safely(self):
        task, _ = self.advance_to(self.make_task(), TaskState.RUNNING)
        plan = self.planner.inspect(self.database, task.contract.task_id)
        self.assertEqual(plan.disposition, RecoveryDisposition.RESTART_SAFE_BOUNDARY)

    def test_unresolved_operation_blocks_resume_until_reconciliation(self):
        task, _ = self.create_task(self.make_task())
        self.prepare_operation(task)
        plan = self.planner.inspect(self.database, task.contract.task_id)
        self.assertEqual(plan.disposition, RecoveryDisposition.RECONCILIATION_REQUIRED)
        self.assertTrue(plan.requires_adapter_reconciliation)
        self.assertEqual(len(plan.unresolved_operation_ids), 1)

    def test_known_operation_after_checkpoint_requires_manual_review(self):
        task, version = self.advance_to(self.make_task(), TaskState.CHECKPOINTING)
        checkpoint = self.save_checkpoint(
            task, version, created_at=datetime(2026, 1, 1, tzinfo=timezone.utc)
        )
        current = self.database
        with current.transaction() as unit_of_work:
            stored = unit_of_work.get_task(task.contract.task_id).task
        operation = self.prepare_operation(
            stored,
            sequence=version + 2,
            created_at=datetime(2026, 1, 2, tzinfo=timezone.utc),
        )
        with self.database.transaction() as unit_of_work:
            unit_of_work.complete_operation(
                operation.operation_id,
                OperationStatus.SUCCEEDED,
                self.event(stored, "operation.succeeded", version + 3),
                result_ref="receipt:after-checkpoint",
            )
        plan = self.planner.inspect(self.database, task.contract.task_id)
        self.assertEqual(plan.disposition, RecoveryDisposition.MANUAL_INTERVENTION)
        self.assertEqual(plan.checkpoint_id, checkpoint.checkpoint_id)

    def test_recovery_order_uses_event_sequence_not_wall_clock(self):
        task, version = self.advance_to(self.make_task(), TaskState.CHECKPOINTING)
        checkpoint = self.save_checkpoint(
            task, version, created_at=datetime(2026, 1, 2, tzinfo=timezone.utc)
        )
        with self.database.transaction() as unit_of_work:
            stored = unit_of_work.get_task(task.contract.task_id).task
        operation = self.prepare_operation(
            stored,
            sequence=version + 2,
            created_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        )
        with self.database.transaction() as unit_of_work:
            unit_of_work.complete_operation(
                operation.operation_id,
                OperationStatus.SUCCEEDED,
                self.event(stored, "operation.succeeded", version + 3),
                result_ref="receipt:clock-skew",
            )
        plan = self.planner.inspect(self.database, task.contract.task_id)
        self.assertEqual(plan.disposition, RecoveryDisposition.MANUAL_INTERVENTION)
        self.assertEqual(plan.checkpoint_id, checkpoint.checkpoint_id)

    def test_known_operation_without_checkpoint_prevents_restart(self):
        task, _ = self.create_task(self.make_task())
        operation = self.prepare_operation(task)
        with self.database.transaction() as unit_of_work:
            unit_of_work.complete_operation(
                operation.operation_id,
                OperationStatus.SUCCEEDED,
                self.event(task, "operation.succeeded", 3),
                result_ref="receipt:known",
            )
        plan = self.planner.inspect(self.database, task.contract.task_id)
        self.assertEqual(plan.disposition, RecoveryDisposition.MANUAL_INTERVENTION)

    def test_assigned_task_requires_worker_reassignment(self):
        task, _ = self.advance_to(self.make_task(), TaskState.ASSIGNED)
        plan = self.planner.inspect(self.database, task.contract.task_id)
        self.assertEqual(plan.disposition, RecoveryDisposition.REASSIGN_REQUIRED)

    def test_assigned_task_with_checkpoint_requires_restore_first(self):
        task, version = self.advance_to(self.make_task(), TaskState.ASSIGNED)
        checkpoint = self.save_checkpoint(task, version)
        plan = self.planner.inspect(self.database, task.contract.task_id)
        self.assertEqual(plan.disposition, RecoveryDisposition.RESTORE_CHECKPOINT)
        self.assertEqual(plan.checkpoint_id, checkpoint.checkpoint_id)

    def test_waiting_user_and_external_states_are_not_auto_resumed(self):
        task, version = self.advance_to(self.make_task(), TaskState.RUNNING)
        waiting_user, _ = self.update_task(task, version, TaskState.WAITING_USER)
        user_plan = self.planner.inspect(self.database, waiting_user.contract.task_id)
        self.assertEqual(user_plan.disposition, RecoveryDisposition.WAIT_FOR_USER)

        external_task, external_version = self.advance_to(self.make_task(), TaskState.RUNNING)
        external_task, _ = self.update_task(external_task, external_version, TaskState.WAITING_EXTERNAL)
        external_plan = self.planner.inspect(self.database, external_task.contract.task_id)
        self.assertEqual(external_plan.disposition, RecoveryDisposition.WAIT_FOR_EXTERNAL)

    def test_terminal_task_is_not_reopened(self):
        task, version = self.create_task(self.make_task())
        cancelled, _ = self.update_task(task, version, TaskState.CANCELLED)
        plan = self.planner.inspect(self.database, cancelled.contract.task_id)
        self.assertEqual(plan.disposition, RecoveryDisposition.TERMINAL)

    def test_terminal_task_with_unresolved_side_effect_requires_manual_reconciliation(self):
        task, _ = self.create_task(self.make_task())
        self.prepare_operation(task)
        cancelled = task.transition(TaskState.CANCELLED)
        with self.database.transaction() as unit_of_work:
            unit_of_work.update_task(
                cancelled,
                self.event(cancelled, "task.cancelled", 3),
                expected_version=1,
            )
        plan = self.planner.inspect(self.database, cancelled.contract.task_id)
        self.assertEqual(plan.disposition, RecoveryDisposition.MANUAL_INTERVENTION)
        self.assertTrue(plan.requires_adapter_reconciliation)
        self.assertIn("without reopening", plan.reason)

    def test_task_checkpoint_and_unresolved_operation_survive_database_reopen(self):
        task, version = self.advance_to(self.make_task(), TaskState.CHECKPOINTING)
        checkpoint = self.save_checkpoint(task, version)
        with self.database.transaction() as unit_of_work:
            current_task = unit_of_work.get_task(task.contract.task_id).task
        operation = self.prepare_operation(
            current_task,
            sequence=version + 2,
            created_at=datetime(2026, 1, 2, tzinfo=timezone.utc),
        )

        reopened = SQLiteDatabase(self.database.path)
        reopened.initialize()
        plan = self.planner.inspect(reopened, task.contract.task_id)
        self.assertEqual(plan.disposition, RecoveryDisposition.RECONCILIATION_REQUIRED)
        self.assertEqual(plan.checkpoint_id, checkpoint.checkpoint_id)
        self.assertEqual(plan.unresolved_operation_ids, (operation.operation_id,))
        with reopened.transaction() as unit_of_work:
            restored_checkpoint = unit_of_work.latest_checkpoint(task.contract.task_id)
        self.assertEqual(restored_checkpoint, checkpoint)

    def test_missing_task_is_reported(self):
        with self.assertRaises(KeyError):
            self.planner.inspect(self.database, TaskId.new())


if __name__ == "__main__":
    unittest.main()
