import tempfile
import unittest
from pathlib import Path
from datetime import datetime, timedelta, timezone

from age_new.agent_runtime import (
    AgentConfigurationConflict, AgentNotFound, AgentRuntime, AgentScopeConflict,
)
from age_new.domain import (
    AcceptanceCriterion, AgentId, AgentState, AgentTransitionCause, AttemptId,
    ConversationId, DomainEvent, ExecutionSessionId,
    Task, TaskContract, TaskId, TaskState, TabId, WorkspaceId,
)
from age_new.persistence import SQLiteDatabase
from age_new.task_leases import TaskLeaseManager


class AgentRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.database = SQLiteDatabase(Path(self.temp_dir.name) / "agent-runtime.sqlite3")
        self.database.initialize()
        self.runtime = AgentRuntime(self.database)
        self.lease_now = datetime.now(timezone.utc) + timedelta(seconds=10)
        self.lease_manager = TaskLeaseManager(
            self.database, clock=lambda: self.lease_now,
        )
        self.workspace_id = WorkspaceId("workspace-1")
        self.tab_id = TabId("tab-1")
        self.conversation_id = ConversationId("conversation-1")
        self.capabilities = ("conversation.reply", "context.read")

    def tearDown(self):
        self.temp_dir.cleanup()

    def create_assigned_task(self, agent_id, task_id=None):
        task_id = task_id or TaskId("task-1")
        task = Task(
            TaskContract(
                task_id=task_id,
                workspace_id=self.workspace_id,
                goal="Run a bounded task",
                scope="Agent Runtime integration",
                acceptance_criteria=(
                    AcceptanceCriterion("complete", "Complete task", ("test",)),
                ),
            ),
            assigned_agent_id=agent_id,
            attempt_id=AttemptId("attempt-1"),
            execution_session_id=ExecutionSessionId("session-1"),
        )
        event = DomainEvent.now(
            event_type="task.created", sequence=1,
            payload={"state": task.state.value},
            task_id=task_id, workspace_id=self.workspace_id,
        )
        with self.database.transaction() as unit_of_work:
            unit_of_work.create_task(task, event)
            current = task
            for sequence, state in enumerate((
                TaskState.PLANNED, TaskState.READY, TaskState.QUEUED, TaskState.ASSIGNED,
            ), start=2):
                current = current.transition(
                    state, at=current.updated_at + timedelta(seconds=1),
                )
                unit_of_work.update_task(
                    current,
                    DomainEvent.now(
                        event_type="task.state_changed", sequence=sequence,
                        payload={"state": current.state.value},
                        task_id=task_id, workspace_id=self.workspace_id,
                    ),
                    expected_version=sequence - 1,
                )
        return task_id

    def test_primary_agent_is_created_on_conversation_and_reused_idempotently(self):
        first = self.runtime.ensure_primary_agent(
            self.workspace_id, self.tab_id, self.conversation_id,
            capability_refs=self.capabilities,
            outbox_destinations=("agent-events",),
        )
        second = self.runtime.ensure_primary_agent(
            self.workspace_id, self.tab_id, self.conversation_id,
            capability_refs=self.capabilities,
        )
        self.assertEqual(first.agent.contract.agent_id, second.agent.contract.agent_id)
        self.assertEqual(first.version, second.version)
        self.assertEqual(second.agent.state, AgentState.DORMANT)
        with self.database.transaction() as unit_of_work:
            events = unit_of_work.connection.execute(
                "SELECT COUNT(*) AS count FROM events WHERE agent_id = ?",
                (str(first.agent.contract.agent_id),),
            ).fetchone()["count"]
            outbox = unit_of_work.outbox.list_pending(unit_of_work.connection)
        self.assertEqual(events, 1)
        self.assertEqual(len(outbox), 1)

    def test_subordinate_registration_is_idempotent_by_stable_agent_id(self):
        primary = self.runtime.ensure_primary_agent(
            self.workspace_id, self.tab_id, self.conversation_id,
        )
        first = self.runtime.create_subordinate_agent(
            primary.agent.contract.agent_id,
            agent_id=AgentId("agent-child"),
            capability_refs=("context.read",),
        )
        second = self.runtime.create_subordinate_agent(
            primary.agent.contract.agent_id,
            agent_id=AgentId("agent-child"),
            capability_refs=("context.read",),
        )
        self.assertEqual(first.agent.contract.agent_id, second.agent.contract.agent_id)
        self.assertEqual(first.version, second.version)

    def test_existing_primary_rejects_capability_or_tab_scope_rewrite(self):
        self.runtime.ensure_primary_agent(
            self.workspace_id, self.tab_id, self.conversation_id,
            capability_refs=self.capabilities,
        )
        with self.assertRaises(AgentConfigurationConflict):
            self.runtime.ensure_primary_agent(
                self.workspace_id, self.tab_id, self.conversation_id,
                capability_refs=("conversation.reply",),
            )
        with self.assertRaises(AgentScopeConflict):
            self.runtime.ensure_primary_agent(
                self.workspace_id, TabId("tab-2"), self.conversation_id,
                capability_refs=self.capabilities,
            )

    def test_explicit_task_assignment_activates_and_task_wait_returns_dormant(self):
        agent = self.runtime.ensure_primary_agent(
            self.workspace_id, self.tab_id, self.conversation_id,
            capability_refs=self.capabilities,
        )
        task_id = self.create_assigned_task(agent.agent.contract.agent_id)
        active = self.runtime.activate_for_task(agent.agent.contract.agent_id, task_id)
        self.assertEqual(active.agent.state, AgentState.ACTIVE)
        lease = self.lease_manager.acquire(
            task_id, agent.agent.contract.agent_id,
            AttemptId("attempt-1"), ExecutionSessionId("session-1"),
        ).lease
        with self.assertRaisesRegex(ValueError, "waiting Task state"):
            self.runtime.return_to_dormant(
                agent.agent.contract.agent_id, task_id,
                cause=AgentTransitionCause.TASK_WAITING,
            )
        with self.database.transaction() as unit_of_work:
            task = unit_of_work.get_task(task_id).task
            running = task.transition(
                TaskState.RUNNING, at=self.lease_now + timedelta(seconds=1),
            )
            unit_of_work.update_task(
                running,
                DomainEvent.now(
                    event_type="task.state_changed", sequence=8,
                    payload={"state": running.state.value},
                    task_id=task_id, workspace_id=self.workspace_id,
                ),
                expected_version=5,
                lease_id=lease.lease_id, fencing_token=lease.fencing_token,
                lease_now=self.lease_now + timedelta(seconds=1),
            )
            waiting = running.transition(
                TaskState.WAITING_USER, at=self.lease_now + timedelta(seconds=2),
            )
            unit_of_work.update_task(
                waiting,
                DomainEvent.now(
                    event_type="task.state_changed", sequence=9,
                    payload={"state": waiting.state.value},
                    task_id=task_id, workspace_id=self.workspace_id,
                ),
                expected_version=6,
                lease_id=lease.lease_id, fencing_token=lease.fencing_token,
                lease_now=self.lease_now + timedelta(seconds=2),
            )
        dormant = self.runtime.return_to_dormant(
            agent.agent.contract.agent_id, task_id,
            cause=AgentTransitionCause.TASK_WAITING,
        )
        self.assertEqual(dormant.agent.state, AgentState.DORMANT)
        with self.database.transaction() as unit_of_work:
            task = unit_of_work.get_task(task_id)
        self.assertEqual(task.task.assigned_agent_id, agent.agent.contract.agent_id)

    def test_tab_close_suspends_all_logical_agents_without_cancelling_tasks(self):
        primary = self.runtime.ensure_primary_agent(
            self.workspace_id, self.tab_id, self.conversation_id,
            capability_refs=self.capabilities,
        )
        subordinate = self.runtime.create_subordinate_agent(
            primary.agent.contract.agent_id, agent_id=AgentId("agent-child"),
            capability_refs=("context.read",),
        )
        task_id = self.create_assigned_task(primary.agent.contract.agent_id)
        self.runtime.activate_for_task(primary.agent.contract.agent_id, task_id)

        suspended = self.runtime.suspend_conversation_agents(
            self.workspace_id, self.tab_id, self.conversation_id,
        )
        self.assertEqual(len(suspended), 2)
        self.assertTrue(all(item.agent.state is AgentState.SUSPENDED for item in suspended))
        with self.database.transaction() as unit_of_work:
            task = unit_of_work.get_task(task_id)
        self.assertEqual(task.task.assigned_agent_id, primary.agent.contract.agent_id)
        self.assertEqual(task.task.state.value, "Assigned")

        resumed = self.runtime.resume_conversation_agents(
            self.workspace_id, self.tab_id, self.conversation_id,
        )
        self.assertEqual(len(resumed), 2)
        self.assertTrue(all(item.agent.state is AgentState.DORMANT for item in resumed))
        self.assertNotEqual(primary.agent.contract.agent_id, subordinate.agent.contract.agent_id)

    def test_ensure_primary_resumes_suspended_primary(self):
        agent = self.runtime.ensure_primary_agent(
            self.workspace_id, self.tab_id, self.conversation_id,
        )
        self.runtime.suspend_conversation_agents(
            self.workspace_id, self.tab_id, self.conversation_id,
        )
        resumed = self.runtime.ensure_primary_agent(
            self.workspace_id, self.tab_id, self.conversation_id,
        )
        self.assertEqual(resumed.agent.contract.agent_id, agent.agent.contract.agent_id)
        self.assertEqual(resumed.agent.state, AgentState.DORMANT)
        self.assertEqual(resumed.version, 3)

    def test_terminated_primary_can_be_replaced_with_new_identity(self):
        agent = self.runtime.ensure_primary_agent(
            self.workspace_id, self.tab_id, self.conversation_id,
        )
        self.runtime.terminate(
            agent.agent.contract.agent_id, task_ownership_reconciled=True,
        )
        replacement = self.runtime.ensure_primary_agent(
            self.workspace_id, self.tab_id, self.conversation_id,
        )
        self.assertNotEqual(replacement.agent.contract.agent_id, agent.agent.contract.agent_id)
        self.assertEqual(replacement.agent.state, AgentState.DORMANT)

    def test_unknown_agent_lookup_raises_not_found(self):
        with self.assertRaises(AgentNotFound):
            self.runtime.get_agent(AgentId("missing"))


if __name__ == "__main__":
    unittest.main()
