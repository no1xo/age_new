import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from age_new.domain import (
    AcceptanceCriterion, DomainEvent, EventId, Task, TaskContract, TaskId,
    TaskState, WorkflowId, WorkspaceId,
)
from age_new.persistence import OutboxDispatcher, SQLiteDatabase, SupervisorAction
from age_new.task_supervisor import (
    TaskSupervisor, TaskSupervisorTransport, UnsupportedSupervisorEvent,
)


class TaskSupervisorTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.database = SQLiteDatabase(Path(self.temp_dir.name) / "supervisor.sqlite3")
        self.database.initialize()
        self.workspace_id = WorkspaceId("workspace-1")
        self.workflow_id = WorkflowId("workflow-1")
        self.now = datetime.now(timezone.utc)
        self.supervisor = TaskSupervisor(
            self.database, clock=lambda: self.now,
        )

    def tearDown(self):
        self.temp_dir.cleanup()

    def make_task(self, task_id, *, dependencies=()):
        return Task(
            TaskContract(
                task_id=TaskId(task_id),
                workspace_id=self.workspace_id,
                goal=f"Task {task_id}",
                scope="Supervisor tests",
                acceptance_criteria=(
                    AcceptanceCriterion("required", "Task completes", ("test",)),
                ),
            ),
            workflow_id=self.workflow_id,
            dependencies=tuple(TaskId(item) for item in dependencies),
        )

    def create_task(self, task):
        event = DomainEvent.now(
            event_type="task.created", sequence=1,
            payload={"state": task.state.value},
            task_id=task.contract.task_id,
            workspace_id=self.workspace_id,
        )
        with self.database.transaction() as unit_of_work:
            unit_of_work.create_task(task, event)
        return event

    def transition(self, task_id, state):
        with self.database.transaction() as unit_of_work:
            current = unit_of_work.get_task(task_id)
            updated = current.task.transition(state)
            event = DomainEvent.now(
                event_type="task.state_changed",
                sequence=unit_of_work.next_task_event_sequence(task_id),
                payload={"state": updated.state.value},
                task_id=task_id,
                workspace_id=self.workspace_id,
            )
            unit_of_work.update_task(
                updated, event, expected_version=current.version,
            )
            return event

    def advance_to_ready(self, task):
        self.create_task(task)
        self.transition(task.contract.task_id, TaskState.PLANNED)
        return self.transition(task.contract.task_id, TaskState.READY)

    def test_ready_event_produces_deterministic_admission_decision(self):
        task = self.make_task("ready")
        event = self.advance_to_ready(task)
        result = self.supervisor.handle_event(event.event_id)
        self.assertFalse(result.duplicate)
        self.assertEqual(result.decision.action, SupervisorAction.READY_FOR_ADMISSION)
        self.assertEqual(result.decision.task_state, TaskState.READY)
        self.assertEqual(result.decision.observed_task_version, 3)
        self.assertEqual(result.decision.ready_task_ids, (task.contract.task_id,))

    def test_duplicate_event_returns_persisted_decision_without_second_processing(self):
        task = self.make_task("duplicate")
        event = self.advance_to_ready(task)
        first = self.supervisor.handle_event(event.event_id)
        second = self.supervisor.handle_event(event.event_id)
        self.assertFalse(first.duplicate)
        self.assertTrue(second.duplicate)
        self.assertEqual(second.decision, first.decision)
        with self.database.transaction() as unit_of_work:
            count = unit_of_work.connection.execute(
                "SELECT COUNT(*) AS count FROM supervisor_inbox WHERE event_id = ?",
                (str(event.event_id),),
            ).fetchone()["count"]
        self.assertEqual(count, 1)

    def test_old_event_reconciles_against_latest_durable_task_state(self):
        task = self.make_task("stale-event")
        ready_event = self.advance_to_ready(task)
        self.transition(task.contract.task_id, TaskState.QUEUED)
        self.transition(task.contract.task_id, TaskState.ASSIGNED)
        running_event = self.transition(task.contract.task_id, TaskState.RUNNING)
        result = self.supervisor.handle_event(ready_event.event_id)
        self.assertEqual(result.decision.event_sequence, ready_event.sequence)
        self.assertEqual(result.decision.task_state, TaskState.RUNNING)
        self.assertEqual(result.decision.observed_task_version, 6)
        self.assertEqual(result.decision.action, SupervisorAction.RECOVERY_CANDIDATE)
        self.assertNotEqual(result.decision.event_id, running_event.event_id)

    def test_ready_child_waits_until_dependency_succeeds(self):
        parent = self.make_task("parent")
        child = self.make_task("child", dependencies=("parent",))
        self.create_task(parent)
        child_event = self.create_task(child)
        self.transition(child.contract.task_id, TaskState.PLANNED)
        ready_event = self.transition(child.contract.task_id, TaskState.READY)
        result = self.supervisor.handle_event(ready_event.event_id)
        self.assertEqual(result.decision.action, SupervisorAction.WAITING_DEPENDENCIES)
        self.assertEqual(result.decision.ready_task_ids, ())

    def test_terminal_task_is_never_reopened_by_supervisor(self):
        task = self.make_task("cancelled")
        self.create_task(task)
        event = self.transition(task.contract.task_id, TaskState.CANCELLED)
        result = self.supervisor.handle_event(event.event_id)
        self.assertEqual(result.decision.action, SupervisorAction.TERMINAL)
        self.assertEqual(result.decision.task_state, TaskState.CANCELLED)

    def test_agent_events_are_not_accepted_as_task_supervisor_input(self):
        task = self.make_task("unsupported")
        self.create_task(task)
        event = DomainEvent.now(
            event_type="agent.state_changed", sequence=2,
            payload={"state": "active"},
            task_id=task.contract.task_id,
            workspace_id=self.workspace_id,
        )
        with self.database.transaction() as unit_of_work:
            unit_of_work.append_event(event)
        with self.assertRaisesRegex(UnsupportedSupervisorEvent, "task-scoped task"):
            self.supervisor.handle_event(event.event_id)


    def test_outbox_dispatch_delivers_to_durable_supervisor_inbox(self):
        task = self.make_task("outbox-delivery")
        event = DomainEvent.now(
            event_type="task.created", sequence=1,
            payload={"state": task.state.value},
            task_id=task.contract.task_id,
            workspace_id=self.workspace_id,
        )
        with self.database.transaction() as unit_of_work:
            unit_of_work.create_task(
                task, event,
                outbox_destinations=(TaskSupervisorTransport.DESTINATION,),
            )
        transport = TaskSupervisorTransport(self.supervisor)
        dispatcher = OutboxDispatcher(
            self.database, transport, worker_id="supervisor-outbox-test",
        )
        result = dispatcher.dispatch_once()
        self.assertEqual(result.claimed, 1)
        self.assertEqual(result.delivered, 1)
        self.assertEqual(result.deferred, 0)
        self.assertEqual(
            self.supervisor.handle_event(event.event_id).decision.action,
            SupervisorAction.NOT_READY,
        )
        repeated = dispatcher.dispatch_once()
        self.assertEqual(repeated.claimed, 0)

    def test_supervisor_decision_survives_lost_outbox_ack_and_redelivery(self):
        task = self.make_task("supervisor-ack-loss")
        event = self.advance_to_ready(task)
        supervisor = self.supervisor
        with self.database.transaction() as unit_of_work:
            unit_of_work.enqueue_outbox(
                event.event_id, TaskSupervisorTransport.DESTINATION,
            )

        class AcceptThenLoseAck:
            def __init__(self):
                self.calls = 0

            def publish(self, destination, delivered_event):
                self.calls += 1
                TaskSupervisorTransport(supervisor).publish(
                    destination, delivered_event,
                )
                if self.calls == 1:
                    raise ConnectionError("ack lost after durable inbox commit")

        transport = AcceptThenLoseAck()
        dispatcher = OutboxDispatcher(
            self.database,
            transport,
            worker_id="supervisor-ack-loss-test",
            clock=lambda: self.now,
        )
        first = dispatcher.dispatch_once()
        self.assertEqual((first.claimed, first.delivered, first.deferred), (1, 0, 1))
        with self.database.transaction() as unit_of_work:
            first_decision = unit_of_work.get_supervisor_decision(event.event_id)
        self.assertIsNotNone(first_decision)

        self.now += timedelta(seconds=1)
        second = dispatcher.dispatch_once()
        self.assertEqual((second.claimed, second.delivered, second.deferred), (1, 1, 0))
        self.assertEqual(transport.calls, 2)
        with self.database.transaction() as unit_of_work:
            second_decision = unit_of_work.get_supervisor_decision(event.event_id)
            count = unit_of_work.connection.execute(
                "SELECT COUNT(*) AS count FROM supervisor_inbox WHERE event_id = ?",
                (str(event.event_id),),
            ).fetchone()["count"]
        self.assertEqual(second_decision, first_decision)
        self.assertEqual(count, 1)

    def test_supervisor_transport_rejects_unowned_destination(self):
        transport = TaskSupervisorTransport(self.supervisor)
        event = DomainEvent.now(
            event_type="task.created", sequence=1,
            payload={},
            task_id=TaskId("transport-task"),
            workspace_id=self.workspace_id,
        )
        with self.assertRaisesRegex(ValueError, "only handles"):
            transport.publish("another-consumer", event)

    def test_missing_event_is_rejected(self):
        with self.assertRaisesRegex(KeyError, "does not exist"):
            self.supervisor.handle_event(EventId("missing-event"))


    def test_supervisor_inbox_decision_survives_database_reinitialization(self):
        task = self.make_task("restart-durable-inbox")
        event = self.advance_to_ready(task)
        first = self.supervisor.handle_event(event.event_id)

        restarted_database = SQLiteDatabase(self.database.path)
        restarted_database.initialize()
        restarted_supervisor = TaskSupervisor(
            restarted_database, clock=lambda: self.now,
        )
        replay = restarted_supervisor.handle_event(event.event_id)

        self.assertFalse(first.duplicate)
        self.assertTrue(replay.duplicate)
        self.assertEqual(replay.decision, first.decision)
        with restarted_database.transaction() as unit_of_work:
            self.assertEqual(
                unit_of_work.connection.execute(
                    "SELECT COUNT(*) FROM supervisor_inbox WHERE event_id = ?",
                    (str(event.event_id),),
                ).fetchone()[0],
                1,
            )


if __name__ == "__main__":
    unittest.main()
