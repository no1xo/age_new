import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from age_new.domain import (
    AcceptanceCriterion, CriterionVerification, Task, TaskContract, TaskId,
    TaskState, VerificationStatus, WorkflowId, WorkspaceId,
)
from age_new.persistence import SQLiteDatabase
from age_new.persistence.task_repository import TaskRecord
from age_new.task_graph import TaskGraphIntegrityError, TaskGraphResolver


class TaskGraphResolverTests(unittest.TestCase):
    def setUp(self):
        self.workspace_id = WorkspaceId("workspace-1")
        self.workflow_id = WorkflowId("workflow-1")
        self.now = datetime.now(timezone.utc)
        self.resolver = TaskGraphResolver()

    def make_task(
        self,
        task_id,
        *,
        dependencies=(),
        state=TaskState.READY,
        workspace_id=None,
        workflow_id=None,
        created_offset=0,
    ):
        contract = TaskContract(
            task_id=TaskId(task_id),
            workspace_id=workspace_id or self.workspace_id,
            goal=f"Task {task_id}",
            scope="Task graph tests",
            acceptance_criteria=(
                AcceptanceCriterion("required", "Task completes", ("test",)),
            ),
        )
        kwargs = {}
        if state is TaskState.SUCCEEDED:
            kwargs["verifications"] = (
                CriterionVerification(
                    "required", VerificationStatus.PASSED,
                    ("evidence:test",), "independent-verifier", self.now,
                ),
            )
            kwargs["side_effects_reconciled"] = True
        return Task(
            contract,
            state=state,
            workflow_id=workflow_id if workflow_id is not None else self.workflow_id,
            dependencies=tuple(TaskId(item) for item in dependencies),
            created_at=self.now + timedelta(seconds=created_offset),
            updated_at=self.now + timedelta(seconds=created_offset),
            **kwargs,
        )

    def record(self, task):
        return TaskRecord(task=task, version=1)

    def test_topological_order_and_ready_waiting_resolution_are_deterministic(self):
        first = self.make_task("a", state=TaskState.SUCCEEDED, created_offset=0)
        second = self.make_task("b", dependencies=("a",), created_offset=1)
        third = self.make_task("c", dependencies=("b",), created_offset=2)
        snapshot = self.resolver.resolve(
            (self.record(third), self.record(first), self.record(second)),
            workspace_id=self.workspace_id,
            workflow_id=self.workflow_id,
        )
        self.assertEqual(snapshot.topological_order, (
            TaskId("a"), TaskId("b"), TaskId("c"),
        ))
        self.assertEqual(snapshot.ready_task_ids, (TaskId("b"),))
        self.assertEqual(snapshot.waiting_task_ids, (TaskId("c"),))
        self.assertEqual(snapshot.blocked_task_ids, ())

    def test_failed_dependency_blocks_ready_descendants(self):
        failed = self.make_task("failed", state=TaskState.FAILED)
        child = self.make_task("child", dependencies=("failed",))
        snapshot = self.resolver.resolve(
            (self.record(failed), self.record(child)),
            workspace_id=self.workspace_id,
            workflow_id=self.workflow_id,
        )
        self.assertEqual(snapshot.blocked_task_ids, (TaskId("child"),))
        self.assertEqual(snapshot.ready_task_ids, ())

    def test_missing_dependency_is_rejected(self):
        task = self.make_task("child", dependencies=("missing",))
        with self.assertRaisesRegex(TaskGraphIntegrityError, "missing dependency"):
            self.resolver.resolve(
                (self.record(task),),
                workspace_id=self.workspace_id,
                workflow_id=self.workflow_id,
            )

    def test_dependency_cycle_is_rejected(self):
        first = self.make_task("a", dependencies=("b",))
        second = self.make_task("b", dependencies=("a",))
        with self.assertRaisesRegex(TaskGraphIntegrityError, "cycle"):
            self.resolver.resolve(
                (self.record(first), self.record(second)),
                workspace_id=self.workspace_id,
                workflow_id=self.workflow_id,
            )

    def test_workspace_and_workflow_boundaries_are_enforced(self):
        task_a = self.make_task("a")
        task_b = self.make_task(
            "b", dependencies=("a",), workflow_id=WorkflowId("workflow-other"),
        )
        with self.assertRaisesRegex(TaskGraphIntegrityError, "workflow boundaries"):
            self.resolver.resolve(
                (self.record(task_a), self.record(task_b)),
                workspace_id=self.workspace_id,
                workflow_id=self.workflow_id,
            )
        wrong_workspace = self.make_task(
            "wrong", workspace_id=WorkspaceId("workspace-other"),
        )
        with self.assertRaisesRegex(TaskGraphIntegrityError, "workspace boundaries"):
            self.resolver.resolve(
                (self.record(task_a), self.record(wrong_workspace)),
                workspace_id=self.workspace_id,
                workflow_id=self.workflow_id,
            )

    def test_durable_workflow_inspection_returns_persisted_dag(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            database = SQLiteDatabase(Path(temp_dir) / "graph.sqlite3")
            database.initialize()
            first = self.make_task("a", state=TaskState.CREATED)
            second = self.make_task(
                "b", state=TaskState.CREATED, dependencies=("a",), created_offset=1,
            )
            with database.transaction() as unit_of_work:
                unit_of_work.create_task(
                    first,
                    self._event(first, 1),
                )
                unit_of_work.create_task(
                    second,
                    self._event(second, 1),
                )
            snapshot = self.resolver.inspect(
                database, self.workspace_id, self.workflow_id,
            )
            self.assertEqual(snapshot.topological_order, (TaskId("a"), TaskId("b")))
            self.assertEqual(snapshot.task_ids, (TaskId("a"), TaskId("b")))

    def test_durable_creation_rejects_missing_dependency_and_rolls_back(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            database = SQLiteDatabase(Path(temp_dir) / "graph.sqlite3")
            database.initialize()
            task = self.make_task("child", state=TaskState.CREATED, dependencies=("missing",))
            with self.assertRaises(TaskGraphIntegrityError):
                with database.transaction() as unit_of_work:
                    unit_of_work.create_task(task, self._event(task, 1))
            with database.transaction() as unit_of_work:
                self.assertIsNone(unit_of_work.get_task(task.contract.task_id))

    @staticmethod
    def _event(task, sequence):
        from age_new.domain import DomainEvent
        return DomainEvent.now(
            event_type="task.created",
            sequence=sequence,
            payload={"state": task.state.value},
            task_id=task.contract.task_id,
            workspace_id=task.contract.workspace_id,
        )


if __name__ == "__main__":
    unittest.main()
