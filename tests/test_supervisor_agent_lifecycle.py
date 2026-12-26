import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from age_new.agent_runtime import AgentRuntime
from age_new.domain import (
    AcceptanceCriterion, AgentId, AgentState, AttemptId, ConversationId, DomainEvent,
    ExecutionSessionId, Task, TaskContract, TaskId, TaskState, TabId,
    WorkflowId, WorkspaceId,
)
from age_new.persistence import OutboxDispatcher, SQLiteDatabase, SupervisorAction
from age_new.task_assignment import AgentUnavailable, TaskAssignmentService
from age_new.task_cancellation import TaskCancellationRegistry
from age_new.task_leases import TaskLeaseManager
from age_new.task_supervisor import TaskSupervisor, TaskSupervisorTransport


class SupervisorAgentLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.database = SQLiteDatabase(Path(self.temp_dir.name) / "supervisor-agent.sqlite3")
        self.database.initialize()
        self.now = datetime.now(timezone.utc) + timedelta(seconds=10)
        self.workspace_id = WorkspaceId("workspace-1")
        self.workflow_id = WorkflowId("workflow-1")
        self.agent_runtime = AgentRuntime(self.database)
        self.assignment = TaskAssignmentService(
            self.database, clock=lambda: self.now,
        )
        self.cancellation_registry = TaskCancellationRegistry()
        self.supervisor = TaskSupervisor(
            self.database,
            clock=lambda: self.now + timedelta(seconds=3),
            cancellation_registry=self.cancellation_registry,
        )

    def tearDown(self):
        self.temp_dir.cleanup()

    def create_assigned_task(self, task_id, *, agent_id=None):
        if agent_id is None:
            agent = self.agent_runtime.ensure_primary_agent(
                self.workspace_id, TabId(f"tab-{task_id}"),
                ConversationId(f"conversation-{task_id}"),
            )
            agent_id = agent.agent.contract.agent_id
        task = Task(
            TaskContract(
                task_id=TaskId(task_id),
                workspace_id=self.workspace_id,
                goal="Supervisor Agent lifecycle",
                scope="Task state and Agent state reconciliation",
                acceptance_criteria=(
                    AcceptanceCriterion("required", "Complete", ("test",)),
                ),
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
        for state in (TaskState.PLANNED, TaskState.READY):
            with self.database.transaction() as unit_of_work:
                current = unit_of_work.get_task(task.contract.task_id)
                updated = current.task.transition(state, at=self.now - timedelta(seconds=2))
                event = DomainEvent.now(
                    event_type="task.state_changed",
                    sequence=unit_of_work.next_task_event_sequence(task.contract.task_id),
                    payload={"state": updated.state.value},
                    task_id=task.contract.task_id,
                    workspace_id=self.workspace_id,
                )
                unit_of_work.update_task(updated, event, expected_version=current.version)
        result = self.assignment.assign(
            task.contract.task_id,
            agent_id,
            AttemptId(f"attempt-{task_id}"),
            ExecutionSessionId(f"session-{task_id}"),
            lease_ttl_seconds=60,
        )
        return result

    def transition(self, assignment, state, *, sequence_offset):
        task_id = assignment.task.task.contract.task_id
        at = self.now + timedelta(seconds=sequence_offset)
        with self.database.transaction() as unit_of_work:
            current = unit_of_work.get_task(task_id)
            updated = current.task.transition(state, at=at)
            event = DomainEvent.now(
                event_type="task.state_changed",
                sequence=unit_of_work.next_task_event_sequence(task_id),
                payload={"state": updated.state.value},
                task_id=task_id,
                workspace_id=self.workspace_id,
                agent_id=assignment.agent.agent.contract.agent_id,
                execution_session_id=assignment.lease.lease.execution_session_id,
            )
            unit_of_work.update_task(
                updated,
                event,
                expected_version=current.version,
                lease_id=assignment.lease.lease.lease_id,
                fencing_token=assignment.lease.lease.fencing_token,
                lease_now=at,
            )
        return event

    def test_waiting_task_retains_agent_assignment_slot_after_agent_becomes_dormant(self):
        assignment = self.create_assigned_task("waiting-retains-slot")
        agent_id = assignment.agent.agent.contract.agent_id
        self.transition(assignment, TaskState.RUNNING, sequence_offset=1)
        waiting_event = self.transition(
            assignment, TaskState.WAITING_EXTERNAL, sequence_offset=2,
        )
        self.supervisor.handle_event(waiting_event.event_id)
        self.assertEqual(
            self.agent_runtime.get_agent(agent_id).agent.state,
            AgentState.DORMANT,
        )

        with self.assertRaises(AgentUnavailable):
            self.create_assigned_task("second-task-same-agent", agent_id=agent_id)

        with self.database.transaction() as unit_of_work:
            first = unit_of_work.get_task(
                assignment.task.task.contract.task_id,
            )
            second = unit_of_work.get_task(TaskId("second-task-same-agent"))
        self.assertEqual(first.task.state, TaskState.WAITING_EXTERNAL)
        self.assertEqual(first.task.assigned_agent_id, agent_id)
        self.assertEqual(second.task.state, TaskState.READY)
        self.assertIsNone(second.task.assigned_agent_id)

    def test_waiting_task_returns_active_agent_to_dormant(self):
        assignment = self.create_assigned_task("waiting")
        token = self.cancellation_registry.register(assignment.task.task.contract.task_id)
        self.transition(assignment, TaskState.RUNNING, sequence_offset=1)
        waiting_event = self.transition(
            assignment, TaskState.WAITING_USER, sequence_offset=2,
        )
        result = self.supervisor.handle_event(waiting_event.event_id)
        self.assertEqual(result.decision.action, SupervisorAction.WAITING_USER)
        agent = self.agent_runtime.get_agent(assignment.agent.agent.contract.agent_id)
        self.assertEqual(agent.agent.state, AgentState.DORMANT)
        self.assertTrue(token.is_cancelled)
        self.assertEqual(token.reason, "task_state_waiting_user")

    def test_blocked_task_blocks_agent_then_unblocks_agent_to_dormant(self):
        assignment = self.create_assigned_task("blocked")
        self.transition(assignment, TaskState.RUNNING, sequence_offset=1)
        blocked_event = self.transition(
            assignment, TaskState.BLOCKED, sequence_offset=2,
        )
        self.supervisor.handle_event(blocked_event.event_id)
        agent_id = assignment.agent.agent.contract.agent_id
        self.assertEqual(self.agent_runtime.get_agent(agent_id).agent.state, AgentState.BLOCKED)

        ready_event = self.transition(
            assignment, TaskState.READY, sequence_offset=3,
        )
        result = self.supervisor.handle_event(ready_event.event_id)
        self.assertEqual(result.decision.action, SupervisorAction.READY_FOR_ADMISSION)
        self.assertEqual(self.agent_runtime.get_agent(agent_id).agent.state, AgentState.DORMANT)

    def test_terminal_task_releases_blocked_agent_to_dormant(self):
        assignment = self.create_assigned_task("terminal-blocked")
        token = self.cancellation_registry.register(assignment.task.task.contract.task_id)
        self.transition(assignment, TaskState.RUNNING, sequence_offset=1)
        blocked_event = self.transition(
            assignment, TaskState.BLOCKED, sequence_offset=2,
        )
        self.supervisor.handle_event(blocked_event.event_id)
        agent_id = assignment.agent.agent.contract.agent_id
        self.assertEqual(self.agent_runtime.get_agent(agent_id).agent.state, AgentState.BLOCKED)

        terminal_event = self.transition(
            assignment, TaskState.CANCELLED, sequence_offset=3,
        )
        result = self.supervisor.handle_event(terminal_event.event_id)
        self.assertEqual(result.decision.action, SupervisorAction.TERMINAL)
        self.assertEqual(self.agent_runtime.get_agent(agent_id).agent.state, AgentState.DORMANT)
        self.assertTrue(token.is_cancelled)
        self.assertEqual(token.reason, "task_state_blocked")

    def test_expired_lease_outbox_delivery_creates_recovery_candidate_without_resuming(self):
        assignment = self.create_assigned_task("expired-recovery")
        token = self.cancellation_registry.register(
            assignment.task.task.contract.task_id,
        )
        self.transition(assignment, TaskState.RUNNING, sequence_offset=1)
        expiry_clock = assignment.lease.lease.expires_at + timedelta(seconds=1)
        lease_manager = TaskLeaseManager(
            self.database, clock=lambda: expiry_clock,
        )
        expired = lease_manager.expire_due(
            limit=10,
            outbox_destinations=(TaskSupervisorTransport.DESTINATION,),
        )
        self.assertEqual(len(expired), 1)
        self.assertEqual(expired[0].lease.status.value, "expired")

        with self.database.transaction() as unit_of_work:
            events = unit_of_work.events.list_for_task(
                unit_of_work.connection, assignment.task.task.contract.task_id,
            )
        expiry_event = next(
            event for event in events if event.event_type == "task.lease_expired"
        )
        dispatcher = OutboxDispatcher(
            self.database,
            TaskSupervisorTransport(self.supervisor),
            worker_id="recovery-supervisor-test",
        )
        dispatched = dispatcher.dispatch_once()
        self.assertEqual(dispatched.claimed, 1)
        self.assertEqual(dispatched.delivered, 1)

        decision = self.supervisor.handle_event(expiry_event.event_id)
        self.assertTrue(decision.duplicate)
        self.assertEqual(
            decision.decision.action, SupervisorAction.RECOVERY_CANDIDATE,
        )
        self.assertEqual(
            self.agent_runtime.get_agent(
                assignment.agent.agent.contract.agent_id,
            ).agent.state,
            AgentState.DORMANT,
        )
        self.assertTrue(token.is_cancelled)
        self.assertEqual(token.reason, "task_lease_expired")
        with self.database.transaction() as unit_of_work:
            stored = unit_of_work.get_task(
                assignment.task.task.contract.task_id,
            )
        # The Supervisor records a recovery decision; it never silently restarts work.
        self.assertEqual(stored.task.state, TaskState.RUNNING)
        self.assertEqual(
            stored.task.assigned_agent_id,
            assignment.agent.agent.contract.agent_id,
        )

    def test_out_of_order_blocked_event_reconciles_requeued_task_before_reassignment(self):
        assignment = self.create_assigned_task("requeue-order")
        old_agent_id = assignment.agent.agent.contract.agent_id
        self.transition(assignment, TaskState.RUNNING, sequence_offset=1)
        blocked_event = self.transition(
            assignment, TaskState.BLOCKED, sequence_offset=2,
        )
        ready_event = self.transition(
            assignment, TaskState.READY, sequence_offset=3,
        )
        new_agent = self.agent_runtime.ensure_primary_agent(
            self.workspace_id, TabId("tab-replacement"),
            ConversationId("conversation-replacement"),
        )
        new_agent_id = new_agent.agent.contract.agent_id
        task_id = assignment.task.task.contract.task_id

        with self.assertRaises(AgentUnavailable):
            self.assignment.assign(
                task_id, new_agent_id,
                AttemptId("replacement-attempt"),
                ExecutionSessionId("replacement-session"),
            )

        result = self.supervisor.handle_event(blocked_event.event_id)
        self.assertEqual(result.decision.task_state, TaskState.READY)
        self.assertEqual(result.decision.action, SupervisorAction.READY_FOR_ADMISSION)
        self.assertEqual(
            self.agent_runtime.get_agent(old_agent_id).agent.state,
            AgentState.DORMANT,
        )
        self.now += timedelta(seconds=4)
        replacement = self.assignment.assign(
            task_id, new_agent_id,
            AttemptId("replacement-attempt"),
            ExecutionSessionId("replacement-session"),
        )
        self.assertEqual(replacement.task.task.assigned_agent_id, new_agent_id)
        self.assertEqual(
            self.agent_runtime.get_agent(old_agent_id).agent.state,
            AgentState.DORMANT,
        )
        self.assertNotEqual(ready_event.event_id, blocked_event.event_id)

    def test_duplicate_task_event_does_not_repeat_agent_lifecycle_transition(self):
        assignment = self.create_assigned_task("duplicate")
        self.transition(assignment, TaskState.RUNNING, sequence_offset=1)
        waiting_event = self.transition(
            assignment, TaskState.WAITING_EXTERNAL, sequence_offset=2,
        )
        first = self.supervisor.handle_event(waiting_event.event_id)
        version_after_first = self.agent_runtime.get_agent(
            assignment.agent.agent.contract.agent_id,
        ).version
        second = self.supervisor.handle_event(waiting_event.event_id)
        version_after_second = self.agent_runtime.get_agent(
            assignment.agent.agent.contract.agent_id,
        ).version
        self.assertFalse(first.duplicate)
        self.assertTrue(second.duplicate)
        self.assertEqual(version_after_first, version_after_second)


    def test_two_agents_in_one_conversation_reconcile_independent_tasks_without_cross_mutation(self):
        primary = self.agent_runtime.ensure_primary_agent(
            self.workspace_id, TabId("tab-shared"),
            ConversationId("conversation-shared"),
        )
        subordinate = self.agent_runtime.create_subordinate_agent(
            primary.agent.contract.agent_id,
            agent_id=AgentId("agent-subordinate"),
            capability_refs=("task.execute",),
        )
        primary_id = primary.agent.contract.agent_id
        subordinate_id = subordinate.agent.contract.agent_id

        agents = self.agent_runtime.list_agents(
            self.workspace_id, TabId("tab-shared"),
            ConversationId("conversation-shared"),
        )
        self.assertEqual({item.agent.contract.agent_id for item in agents},
                         {primary_id, subordinate_id})

        primary_task = self.create_assigned_task(
            "multi-agent-primary-task", agent_id=primary_id,
        )
        subordinate_task = self.create_assigned_task(
            "multi-agent-subordinate-task", agent_id=subordinate_id,
        )
        self.assertEqual(primary_task.task.task.assigned_agent_id, primary_id)
        self.assertEqual(subordinate_task.task.task.assigned_agent_id, subordinate_id)
        self.assertEqual(self.agent_runtime.get_agent(primary_id).agent.state, AgentState.ACTIVE)
        self.assertEqual(self.agent_runtime.get_agent(subordinate_id).agent.state, AgentState.ACTIVE)

        self.transition(primary_task, TaskState.RUNNING, sequence_offset=1)
        self.transition(subordinate_task, TaskState.RUNNING, sequence_offset=1)
        primary_waiting = self.transition(
            primary_task, TaskState.WAITING_USER, sequence_offset=2,
        )
        self.supervisor.handle_event(primary_waiting.event_id)

        self.assertEqual(self.agent_runtime.get_agent(primary_id).agent.state, AgentState.DORMANT)
        self.assertEqual(self.agent_runtime.get_agent(subordinate_id).agent.state, AgentState.ACTIVE)

        subordinate_blocked = self.transition(
            subordinate_task, TaskState.BLOCKED, sequence_offset=2,
        )
        self.supervisor.handle_event(subordinate_blocked.event_id)
        self.assertEqual(self.agent_runtime.get_agent(subordinate_id).agent.state, AgentState.BLOCKED)
        self.assertEqual(self.agent_runtime.get_agent(primary_id).agent.state, AgentState.DORMANT)

        subordinate_ready = self.transition(
            subordinate_task, TaskState.READY, sequence_offset=3,
        )
        self.supervisor.handle_event(subordinate_ready.event_id)
        self.assertEqual(self.agent_runtime.get_agent(subordinate_id).agent.state, AgentState.DORMANT)

        with self.database.transaction() as unit_of_work:
            stored_primary = unit_of_work.get_task(
                primary_task.task.task.contract.task_id,
            )
            stored_subordinate = unit_of_work.get_task(
                subordinate_task.task.task.contract.task_id,
            )
        self.assertEqual(stored_primary.task.state, TaskState.WAITING_USER)
        self.assertEqual(stored_primary.task.assigned_agent_id, primary_id)
        self.assertEqual(stored_subordinate.task.state, TaskState.READY)
        self.assertEqual(stored_subordinate.task.assigned_agent_id, subordinate_id)


if __name__ == "__main__":
    unittest.main()
