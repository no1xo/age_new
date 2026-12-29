import tempfile
import unittest
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from datetime import datetime, timedelta, timezone
from pathlib import Path

from age_new.agent_runtime import AgentRuntime
from age_new.domain import (
    AcceptanceCriterion, AgentState, ConversationId, DomainEvent,
    ExecutionSessionId, AttemptId, Task, TaskContract, TaskId,
    TaskPriority, TaskState, TabId, WorkflowId, WorkspaceId,
)
from age_new.domain.leases import LeaseStatus
from age_new.domain.tasks import TaskAdmissionEvidence
from age_new.persistence import SQLiteDatabase
from age_new.task_assignment import (
    AgentUnavailable, TaskAlreadyOwned, TaskAssignmentDeadlineExpired,
    TaskAssignmentService, TaskNotAdmissible,
)


class TaskAssignmentServiceTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.database = SQLiteDatabase(Path(self.temp_dir.name) / "assignment.sqlite3")
        self.database.initialize()
        self.now = datetime.now(timezone.utc) + timedelta(seconds=10)
        self.workspace_id = WorkspaceId("workspace-1")
        self.workflow_id = WorkflowId("workflow-1")
        self.agent_runtime = AgentRuntime(self.database)
        self.service = TaskAssignmentService(
            self.database, clock=lambda: self.now, max_lease_ttl_seconds=120,
        )

    def tearDown(self):
        self.temp_dir.cleanup()

    @contextmanager
    def advance_clock_after_transaction_lock(self, seconds):
        original = self.database.transaction

        @contextmanager
        def delayed_transaction():
            with original() as unit_of_work:
                self.now += timedelta(seconds=seconds)
                yield unit_of_work

        self.database.transaction = delayed_transaction
        try:
            yield
        finally:
            self.database.transaction = original

    def create_agent(self, suffix="1", *, workspace_id=None, capability_refs=()):
        record = self.agent_runtime.ensure_primary_agent(
            workspace_id or self.workspace_id,
            TabId(f"tab-{suffix}"),
            ConversationId(f"conversation-{suffix}"),
            capability_refs=capability_refs,
        )
        return record.agent.contract.agent_id

    def make_task(self, task_id, *, dependencies=(), deadline=None, required_capabilities=(), priority=TaskPriority.NORMAL):
        return Task(
            TaskContract(
                task_id=TaskId(task_id),
                workspace_id=self.workspace_id,
                goal=f"Assign {task_id}",
                scope="Atomic assignment tests",
                acceptance_criteria=(
                    AcceptanceCriterion("required", "Task completes", ("test",)),
                ),
                deadline=deadline,
                required_capabilities=required_capabilities,
                priority=priority,
            ),
            workflow_id=self.workflow_id,
            dependencies=tuple(TaskId(item) for item in dependencies),
        )

    def create_task(self, task):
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
        return task

    def transition(self, task, state):
        with self.database.transaction() as unit_of_work:
            current = unit_of_work.get_task(task.contract.task_id)
            updated = current.task.transition(state, at=self.now)
            event = DomainEvent.now(
                event_type="task.state_changed",
                sequence=unit_of_work.next_task_event_sequence(task.contract.task_id),
                payload={"state": updated.state.value},
                task_id=task.contract.task_id,
                workspace_id=self.workspace_id,
            )
            unit_of_work.update_task(
                updated, event, expected_version=current.version,
            )
        return updated

    def create_ready_task(self, task_id, *, dependencies=(), deadline=None, required_capabilities=(), priority=TaskPriority.NORMAL):
        task = self.create_task(self.make_task(
            task_id, dependencies=dependencies, deadline=deadline,
            required_capabilities=required_capabilities, priority=priority,
        ))
        task = self.transition(task, TaskState.PLANNED)
        return self.transition(task, TaskState.READY)

    def assign(self, task, agent_id, *, suffix="1", ttl=30):
        return self.service.assign(
            task.contract.task_id,
            agent_id,
            AttemptId(f"attempt-{suffix}"),
            ExecutionSessionId(f"session-{suffix}"),
            lease_ttl_seconds=ttl,
        )

    def test_assignment_atomically_queues_assigns_activates_and_fences_task(self):
        agent_id = self.create_agent()
        task = self.create_ready_task("task-1")
        result = self.assign(task, agent_id)
        self.assertEqual(result.task.task.state, TaskState.ASSIGNED)
        self.assertEqual(result.task.task.assigned_agent_id, agent_id)
        self.assertEqual(result.agent.agent.state, AgentState.ACTIVE)
        self.assertEqual(result.lease.lease.status, LeaseStatus.ACTIVE)
        self.assertEqual(result.lease.lease.fencing_token, 1)
        with self.database.transaction() as unit_of_work:
            events = unit_of_work.events.list_for_task(
                unit_of_work.connection, task.contract.task_id,
            )
        self.assertEqual(
            tuple(event.event_type for event in events[-4:]),
            (
                "task.state_changed",
                "task.state_changed",
                "agent.state_changed",
                "task.lease_acquired",
            ),
        )


    def test_assignment_lease_expiry_is_capped_at_task_deadline(self):
        agent_id = self.create_agent("deadline")
        deadline = self.now + timedelta(seconds=5)
        task = self.create_ready_task("deadline-bounded-lease", deadline=deadline)
        result = self.assign(task, agent_id, suffix="deadline", ttl=30)
        self.assertEqual(result.lease.lease.expires_at, deadline)

    def test_assignment_lease_is_capped_by_admission_reservation_after_lock_wait(self):
        agent_id = self.create_agent("admission-expiry")
        task = self.create_ready_task("admission-expiry-bounded-lease")
        with self.database.transaction() as unit_of_work:
            task_record = unit_of_work.get_task(task.contract.task_id)
        reservation_expiry = self.now + timedelta(seconds=20)
        evidence = TaskAdmissionEvidence(
            task_id=task.contract.task_id,
            workspace_id=self.workspace_id,
            task_version=task_record.version,
            policy_decision_ref="policy-decision:assignment-test",
            resource_reservation_ref="resource-reservation:assignment-test",
            evaluated_at=self.now - timedelta(seconds=1),
            expires_at=reservation_expiry,
        )

        with self.advance_clock_after_transaction_lock(10):
            result = self.service.assign(
                task.contract.task_id,
                agent_id,
                AttemptId("attempt-admission-expiry"),
                ExecutionSessionId("session-admission-expiry"),
                lease_ttl_seconds=30,
                admission_evidence=evidence,
            )

        self.assertEqual(
            result.lease.lease.expires_at,
            reservation_expiry - timedelta(seconds=1),
        )
        self.assertLess(
            result.lease.lease.expires_at,
            evidence.expires_at,
        )

    def test_assignment_rejects_reservation_without_post_lock_lease_window(self):
        agent_id = self.create_agent("admission-expired")
        task = self.create_ready_task("admission-expired-before-lease")
        with self.database.transaction() as unit_of_work:
            before = unit_of_work.get_task(task.contract.task_id)
        evidence = TaskAdmissionEvidence(
            task_id=task.contract.task_id,
            workspace_id=self.workspace_id,
            task_version=before.version,
            policy_decision_ref="policy-decision:assignment-expired-test",
            resource_reservation_ref="resource-reservation:assignment-expired-test",
            evaluated_at=self.now - timedelta(seconds=1),
            expires_at=self.now + timedelta(seconds=10),
        )

        with self.advance_clock_after_transaction_lock(9.5):
            with self.assertRaisesRegex(TaskNotAdmissible, "bounded Task lease"):
                self.service.assign(
                    task.contract.task_id,
                    agent_id,
                    AttemptId("attempt-admission-expired"),
                    ExecutionSessionId("session-admission-expired"),
                    lease_ttl_seconds=30,
                    admission_evidence=evidence,
                )

        with self.database.transaction() as unit_of_work:
            after = unit_of_work.get_task(task.contract.task_id)
            agent = unit_of_work.get_agent(agent_id)
            lease = unit_of_work.get_active_task_lease(task.contract.task_id)
            events = unit_of_work.events.list_for_task(
                unit_of_work.connection, task.contract.task_id,
            )
        self.assertEqual(after.version, before.version)
        self.assertEqual(after.task.state, TaskState.READY)
        self.assertEqual(agent.agent.state, AgentState.DORMANT)
        self.assertIsNone(lease)
        self.assertFalse(any(event.event_type == "task.admission_accepted" for event in events))

    def test_identical_active_assignment_retry_returns_existing_lease(self):
        agent_id = self.create_agent()
        task = self.create_ready_task("idempotent-assignment")
        first = self.assign(task, agent_id)
        with self.database.transaction() as unit_of_work:
            event_count_before = unit_of_work.connection.execute(
                "SELECT COUNT(*) AS count FROM events WHERE task_id = ?",
                (str(task.contract.task_id),),
            ).fetchone()["count"]
        retry = self.assign(task, agent_id)
        with self.database.transaction() as unit_of_work:
            event_count_after = unit_of_work.connection.execute(
                "SELECT COUNT(*) AS count FROM events WHERE task_id = ?",
                (str(task.contract.task_id),),
            ).fetchone()["count"]
        self.assertEqual(retry.task.version, first.task.version)
        self.assertEqual(retry.agent.version, first.agent.version)
        self.assertEqual(retry.lease.lease.lease_id, first.lease.lease.lease_id)
        self.assertEqual(retry.lease.lease.fencing_token, first.lease.lease.fencing_token)
        self.assertEqual(event_count_after, event_count_before)

    def test_changed_agent_or_attempt_cannot_reuse_existing_assignment(self):
        first_agent = self.create_agent("first")
        second_agent = self.create_agent("second")
        task = self.create_ready_task("assignment-conflict")
        self.assign(task, first_agent)
        with self.assertRaises(TaskAlreadyOwned):
            self.service.assign(
                task.contract.task_id, second_agent,
                AttemptId("attempt-1"), ExecutionSessionId("session-1"),
            )
        with self.assertRaises(TaskAlreadyOwned):
            self.service.assign(
                task.contract.task_id, first_agent,
                AttemptId("different-attempt"), ExecutionSessionId("different-session"),
            )

    def test_expired_assignment_lease_is_not_returned_as_idempotent_success(self):
        agent_id = self.create_agent()
        task = self.create_ready_task("expired-idempotent")
        self.assign(task, agent_id, ttl=2)
        self.now += timedelta(seconds=3)
        with self.assertRaises(TaskAlreadyOwned):
            self.assign(task, agent_id, ttl=2)

    def test_assignment_rejects_task_that_is_not_ready(self):
        agent_id = self.create_agent()
        task = self.create_task(self.make_task("not-ready"))
        with self.assertRaises(TaskNotAdmissible):
            self.assign(task, agent_id)
        self.assertEqual(self.agent_runtime.get_agent(agent_id).agent.state, AgentState.DORMANT)

    def test_assignment_rejects_unsucceeded_dependencies(self):
        self.create_task(self.make_task("parent"))
        child = self.create_ready_task("child", dependencies=("parent",))
        agent_id = self.create_agent()
        with self.assertRaisesRegex(TaskNotAdmissible, "dependencies"):
            self.assign(child, agent_id)
        self.assertEqual(self.agent_runtime.get_agent(agent_id).agent.state, AgentState.DORMANT)

    def test_assignment_requires_same_workspace_and_dormant_agent(self):
        task = self.create_ready_task("task-scope")
        wrong_agent = self.create_agent("wrong", workspace_id=WorkspaceId("workspace-other"))
        with self.assertRaises(AgentUnavailable):
            self.assign(task, wrong_agent)
        agent_id = self.create_agent("active")
        owner_task = self.create_ready_task("active-owner")
        self.assign(owner_task, agent_id)
        with self.assertRaises(AgentUnavailable):
            self.assign(task, agent_id)


    def test_assignment_requires_agent_capability_declarations_to_cover_task(self):
        task = self.create_ready_task(
            "capability-match",
            required_capabilities=("browser.read", "browser.click"),
            priority=TaskPriority.HIGH,
        )
        insufficient = self.create_agent(
            "insufficient", capability_refs=("browser.read",),
        )
        with self.assertRaisesRegex(AgentUnavailable, "required capabilities"):
            self.assign(task, insufficient)
        compatible = self.create_agent(
            "compatible",
            capability_refs=("browser.read", "browser.click", "context.read"),
        )
        result = self.assign(task, compatible, suffix="capability-match")
        self.assertEqual(result.task.task.state, TaskState.ASSIGNED)
        self.assertEqual(result.agent.agent.contract.capability_refs, (
            "browser.read", "browser.click", "context.read",
        ))


    def test_assignment_cannot_duplicate_task_ownership(self):
        agent_id = self.create_agent()
        task = self.create_ready_task("task-duplicate")
        first = self.assign(task, agent_id)
        with self.assertRaises(TaskAlreadyOwned):
            self.assign(task, agent_id, suffix="second")
        self.assertEqual(first.lease.lease.fencing_token, 1)
        with self.database.transaction() as unit_of_work:
            leases = unit_of_work.connection.execute(
                "SELECT COUNT(*) AS count FROM task_leases WHERE task_id = ?",
                (str(task.contract.task_id),),
            ).fetchone()["count"]
        self.assertEqual(leases, 1)

    def test_agent_cannot_be_assigned_a_second_nonterminal_task(self):
        agent_id = self.create_agent()
        first = self.create_ready_task("first-task")
        second = self.create_ready_task("second-task")
        self.assign(first, agent_id)
        with self.assertRaises(AgentUnavailable):
            self.assign(second, agent_id)

    def test_assignment_rechecks_deadline_after_waiting_for_writer_lock(self):
        agent_id = self.create_agent("deadline-lock-wait")
        task = self.create_ready_task(
            "deadline-lock-wait", deadline=self.now + timedelta(seconds=2),
        )
        with self.advance_clock_after_transaction_lock(3):
            with self.assertRaises(TaskAssignmentDeadlineExpired):
                self.assign(task, agent_id, suffix="deadline-lock-wait")
        with self.database.transaction() as unit_of_work:
            stored = unit_of_work.get_task(task.contract.task_id)
            active_leases = unit_of_work.connection.execute(
                "SELECT COUNT(*) AS count FROM task_leases WHERE task_id = ? AND status = 'active'",
                (str(task.contract.task_id),),
            ).fetchone()["count"]
        self.assertEqual(stored.task.state, TaskState.READY)
        self.assertEqual(active_leases, 0)

    def test_expired_task_deadline_is_rejected_without_mutation(self):
        agent_id = self.create_agent()
        task = self.create_ready_task(
            "deadline-task", deadline=self.now - timedelta(seconds=1),
        )
        with self.assertRaises(TaskAssignmentDeadlineExpired):
            self.assign(task, agent_id)
        with self.database.transaction() as unit_of_work:
            stored = unit_of_work.get_task(task.contract.task_id)
        self.assertEqual(stored.task.state, TaskState.READY)

    def test_lease_ttl_is_bounded_before_any_state_change(self):
        agent_id = self.create_agent()
        task = self.create_ready_task("ttl-task")
        with self.assertRaises(ValueError):
            self.assign(task, agent_id, ttl=121)
        with self.database.transaction() as unit_of_work:
            stored = unit_of_work.get_task(task.contract.task_id)
        self.assertEqual(stored.task.state, TaskState.READY)


    def test_concurrent_agents_cannot_acquire_the_same_task(self):
        task = self.create_ready_task("concurrent-task")
        agents = (
            self.create_agent("race-a"),
            self.create_agent("race-b"),
        )
        barrier = Barrier(2)

        def assign(agent_id, suffix):
            barrier.wait()
            try:
                result = self.service.assign(
                    task.contract.task_id,
                    agent_id,
                    AttemptId(f"race-attempt-{suffix}"),
                    ExecutionSessionId(f"race-session-{suffix}"),
                    lease_ttl_seconds=30,
                )
                return ("assigned", result)
            except (TaskAlreadyOwned, TaskNotAdmissible, AgentUnavailable) as error:
                return ("rejected", type(error))

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = tuple(executor.map(
                lambda pair: assign(*pair),
                ((agents[0], "a"), (agents[1], "b")),
            ))
        winners = [value for status, value in results if status == "assigned"]
        self.assertEqual(len(winners), 1)
        winner = winners[0]
        with self.database.transaction() as unit_of_work:
            stored = unit_of_work.get_task(task.contract.task_id)
            active_leases = unit_of_work.connection.execute(
                "SELECT COUNT(*) AS count FROM task_leases WHERE task_id = ? AND status = 'active'",
                (str(task.contract.task_id),),
            ).fetchone()["count"]
        self.assertEqual(stored.task.assigned_agent_id, winner.agent.agent.contract.agent_id)
        self.assertEqual(active_leases, 1)
        states = {
            agent_id: self.agent_runtime.get_agent(agent_id).agent.state
            for agent_id in agents
        }
        self.assertEqual(
            sum(state is AgentState.ACTIVE for state in states.values()), 1,
        )
        self.assertEqual(
            sum(state is AgentState.DORMANT for state in states.values()), 1,
        )

    def test_concurrent_tasks_cannot_acquire_the_same_agent(self):
        agent_id = self.create_agent("shared-agent")
        tasks = (
            self.create_ready_task("concurrent-task-a"),
            self.create_ready_task("concurrent-task-b"),
        )
        barrier = Barrier(2)

        def assign(task, suffix):
            barrier.wait()
            try:
                result = self.service.assign(
                    task.contract.task_id,
                    agent_id,
                    AttemptId(f"shared-attempt-{suffix}"),
                    ExecutionSessionId(f"shared-session-{suffix}"),
                    lease_ttl_seconds=30,
                )
                return ("assigned", result)
            except (TaskAlreadyOwned, TaskNotAdmissible, AgentUnavailable) as error:
                return ("rejected", type(error))

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = tuple(executor.map(
                lambda pair: assign(*pair),
                ((tasks[0], "a"), (tasks[1], "b")),
            ))
        winners = [value for status, value in results if status == "assigned"]
        self.assertEqual(len(winners), 1)
        with self.database.transaction() as unit_of_work:
            states = {
                task.contract.task_id: unit_of_work.get_task(task.contract.task_id).task.state
                for task in tasks
            }
            active_leases = unit_of_work.connection.execute(
                "SELECT COUNT(*) AS count FROM task_leases WHERE agent_id = ? AND status = 'active'",
                (str(agent_id),),
            ).fetchone()["count"]
        self.assertEqual(
            sum(state is TaskState.ASSIGNED for state in states.values()), 1,
        )
        self.assertEqual(
            sum(state is TaskState.READY for state in states.values()), 1,
        )
        self.assertEqual(active_leases, 1)
        self.assertEqual(
            self.agent_runtime.get_agent(agent_id).agent.state, AgentState.ACTIVE,
        )

if __name__ == "__main__":
    unittest.main()
