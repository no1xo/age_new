import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from age_new.domain import (
    Agent, AgentContract, AgentId, AgentState, AgentTransitionCause,
    AcceptanceCriterion, ConversationId, DomainEvent, TabId, Task, TaskContract,
    TaskId, TaskState, WorkspaceId,
)
from age_new.persistence import AgentConcurrencyConflict, SQLiteDatabase


class DurableAgentRepositoryTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.database = SQLiteDatabase(Path(self.temp_dir.name) / "agents.sqlite3")
        self.database.initialize()
        self.now = datetime.now(timezone.utc)
        self.workspace_id = WorkspaceId("workspace-1")
        self.tab_id = TabId("tab-1")
        self.conversation_id = ConversationId("conversation-1")
        self.contract = AgentContract(
            AgentId("agent-1"), self.workspace_id, self.tab_id,
            self.conversation_id, ("conversation.reply", "context.read"),
        )
        self.agent = Agent(self.contract, created_at=self.now, updated_at=self.now)

    def tearDown(self):
        self.temp_dir.cleanup()

    @staticmethod
    def event(agent, event_type, *, task_id=None, sequence=None):
        contract = agent.contract
        return DomainEvent.now(
            event_type=event_type,
            sequence=sequence if sequence is not None else agent.version,
            payload={"state": agent.state.value, "version": agent.version},
            workspace_id=contract.workspace_id,
            tab_id=contract.tab_id,
            conversation_id=contract.conversation_id,
            agent_id=contract.agent_id,
            task_id=task_id,
        )

    def create_assigned_task(self, task_id=None, assigned_agent_id=None):
        task_id = task_id or TaskId("task-1")
        task = Task(
            TaskContract(
                task_id=task_id,
                workspace_id=self.workspace_id,
                goal="Execute a bounded test task",
                scope="Agent lifecycle integration",
                acceptance_criteria=(
                    AcceptanceCriterion("complete", "Complete task", ("test",)),
                ),
            ),
            assigned_agent_id=assigned_agent_id or self.contract.agent_id,
        )
        event = DomainEvent.now(
            event_type="task.created", sequence=1, payload={"state": task.state.value},
            task_id=task_id, workspace_id=self.workspace_id,
        )
        with self.database.transaction() as unit_of_work:
            unit_of_work.create_task(task, event)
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
                        task_id=task_id, workspace_id=self.workspace_id,
                    ),
                    expected_version=sequence - 1,
                )
        return task_id

    def get_agent(self, agent_id=None):
        with self.database.transaction() as unit_of_work:
            return unit_of_work.get_agent(agent_id or self.contract.agent_id)

    def create_agent(self, agent=None, destinations=()):
        agent = agent or self.agent
        with self.database.transaction() as unit_of_work:
            return unit_of_work.create_agent(
                agent, self.event(agent, "agent.created"),
                outbox_destinations=destinations,
            )

    def test_create_round_trip_and_outbox_share_transaction(self):
        created = self.create_agent(destinations=("agent-events",))
        restored = self.get_agent()
        self.assertEqual(created.version, 1)
        self.assertEqual(restored.version, 1)
        self.assertEqual(restored.agent, self.agent)
        with self.database.transaction() as unit_of_work:
            events = unit_of_work.events.list_for_task(
                unit_of_work.connection, TaskId("unused")
            )
            agent_events = unit_of_work.connection.execute(
                "SELECT event_type, sequence FROM events WHERE agent_id = ?",
                (str(self.contract.agent_id),),
            ).fetchall()
            outbox = unit_of_work.outbox.list_pending(unit_of_work.connection)
        self.assertEqual(events, ())
        self.assertEqual([(row["event_type"], row["sequence"]) for row in agent_events], [("agent.created", 1)])
        self.assertEqual(len(outbox), 1)

    def test_task_assignment_transition_is_persisted_with_matching_event(self):
        self.create_agent()
        task_id = self.create_assigned_task()
        active = self.agent.transition(
            AgentState.ACTIVE,
            cause=AgentTransitionCause.TASK_ASSIGNED,
            task_id=task_id,
            at=self.now + timedelta(seconds=1),
        )
        event = self.event(active, "agent.state_changed", task_id=task_id, sequence=6)
        with self.database.transaction() as unit_of_work:
            record = unit_of_work.update_agent(
                active, event, expected_version=1,
                cause=AgentTransitionCause.TASK_ASSIGNED, task_id=task_id,
            )
        restored = self.get_agent()
        self.assertEqual(record.version, 2)
        self.assertEqual(restored.agent.state, AgentState.ACTIVE)
        self.assertEqual(restored.version, 2)

    def test_agent_cannot_activate_for_a_task_owned_by_another_agent(self):
        self.create_agent()
        task_id = self.create_assigned_task(assigned_agent_id=AgentId("other-agent"))
        active = self.agent.transition(
            AgentState.ACTIVE,
            cause=AgentTransitionCause.TASK_ASSIGNED,
            task_id=task_id,
            at=self.now + timedelta(seconds=1),
        )
        with self.assertRaisesRegex(ValueError, "assign the Task to this Agent"):
            with self.database.transaction() as unit_of_work:
                unit_of_work.update_agent(
                    active, self.event(active, "agent.state_changed", task_id=task_id, sequence=7),
                    expected_version=1, cause=AgentTransitionCause.TASK_ASSIGNED,
                    task_id=task_id,
                )
        self.assertEqual(self.get_agent().agent.state, AgentState.DORMANT)

    def test_stale_agent_version_is_rejected_without_appending_event(self):
        self.create_agent()
        task_id = self.create_assigned_task()
        active = self.agent.transition(
            AgentState.ACTIVE,
            cause=AgentTransitionCause.TASK_ASSIGNED,
            task_id=task_id,
            at=self.now + timedelta(seconds=1),
        )
        with self.database.transaction() as unit_of_work:
            unit_of_work.update_agent(
                active, self.event(active, "agent.state_changed", task_id=task_id, sequence=6),
                expected_version=1, cause=AgentTransitionCause.TASK_ASSIGNED,
                task_id=task_id,
            )
        with self.assertRaises(AgentConcurrencyConflict):
            with self.database.transaction() as unit_of_work:
                unit_of_work.update_agent(
                    active, self.event(active, "agent.state_changed", task_id=task_id, sequence=7),
                    expected_version=1, cause=AgentTransitionCause.TASK_ASSIGNED,
                    task_id=task_id,
                )
        with self.database.transaction() as unit_of_work:
            count = unit_of_work.connection.execute(
                "SELECT COUNT(*) AS count FROM events WHERE agent_id = ?",
                (str(self.contract.agent_id),),
            ).fetchone()["count"]
        self.assertEqual(count, 2)

    def test_repository_revalidates_transition_instead_of_trusting_replaced_object(self):
        self.create_agent()
        task_id = self.create_assigned_task()
        forged = Agent(
            self.contract, state=AgentState.ACTIVE, version=2,
            created_at=self.now, updated_at=self.now + timedelta(seconds=1),
        )
        with self.assertRaises(ValueError):
            with self.database.transaction() as unit_of_work:
                unit_of_work.update_agent(
                    forged, self.event(forged, "agent.state_changed", task_id=task_id, sequence=6),
                    expected_version=1, cause=AgentTransitionCause.TAB_REOPENED,
                    task_id=task_id,
                )
        self.assertEqual(self.get_agent().agent.state, AgentState.DORMANT)

    def test_termination_requires_ownership_reconciliation(self):
        self.create_agent()
        terminated = self.agent.transition(
            AgentState.TERMINATED,
            cause=AgentTransitionCause.AGENT_TERMINATED,
            task_ownership_reconciled=True,
            at=self.now + timedelta(seconds=1),
        )
        with self.assertRaises(ValueError):
            with self.database.transaction() as unit_of_work:
                unit_of_work.update_agent(
                    terminated, self.event(terminated, "agent.state_changed"),
                    expected_version=1, cause=AgentTransitionCause.AGENT_TERMINATED,
                )
        with self.database.transaction() as unit_of_work:
            unit_of_work.update_agent(
                terminated, self.event(terminated, "agent.state_changed"),
                expected_version=1, cause=AgentTransitionCause.AGENT_TERMINATED,
                task_ownership_reconciled=True,
            )
        self.assertEqual(self.get_agent().agent.state, AgentState.TERMINATED)

    def test_non_terminal_task_ownership_blocks_agent_termination(self):
        self.create_agent()
        self.create_assigned_task()
        terminated = self.agent.transition(
            AgentState.TERMINATED,
            cause=AgentTransitionCause.AGENT_TERMINATED,
            task_ownership_reconciled=True,
            at=self.now + timedelta(seconds=1),
        )
        with self.assertRaisesRegex(ValueError, "non-terminal task ownership"):
            with self.database.transaction() as unit_of_work:
                unit_of_work.update_agent(
                    terminated, self.event(terminated, "agent.state_changed"),
                    expected_version=1, cause=AgentTransitionCause.AGENT_TERMINATED,
                    task_ownership_reconciled=True,
                )
        self.assertEqual(self.get_agent().agent.state, AgentState.DORMANT)

    def test_parent_agent_cannot_terminate_until_subordinate_is_terminated(self):
        self.create_agent()
        child_contract = AgentContract(
            AgentId("agent-child"), self.workspace_id, self.tab_id,
            self.conversation_id, ("context.read",), is_primary=False,
            parent_agent_id=self.contract.agent_id,
        )
        child = Agent(child_contract, created_at=self.now, updated_at=self.now)
        self.create_agent(child)

        terminated_parent = self.agent.transition(
            AgentState.TERMINATED,
            cause=AgentTransitionCause.AGENT_TERMINATED,
            task_ownership_reconciled=True,
            at=self.now + timedelta(seconds=2),
        )
        with self.assertRaisesRegex(ValueError, "subordinate Agents"):
            with self.database.transaction() as unit_of_work:
                unit_of_work.update_agent(
                    terminated_parent, self.event(terminated_parent, "agent.state_changed"),
                    expected_version=1, cause=AgentTransitionCause.AGENT_TERMINATED,
                    task_ownership_reconciled=True,
                )

        terminated_child = child.transition(
            AgentState.TERMINATED,
            cause=AgentTransitionCause.AGENT_TERMINATED,
            task_ownership_reconciled=True,
            at=self.now + timedelta(seconds=1),
        )
        with self.database.transaction() as unit_of_work:
            unit_of_work.update_agent(
                terminated_child, self.event(terminated_child, "agent.state_changed"),
                expected_version=1, cause=AgentTransitionCause.AGENT_TERMINATED,
                task_ownership_reconciled=True,
            )
        with self.database.transaction() as unit_of_work:
            unit_of_work.update_agent(
                terminated_parent, self.event(terminated_parent, "agent.state_changed"),
                expected_version=1, cause=AgentTransitionCause.AGENT_TERMINATED,
                task_ownership_reconciled=True,
            )
        self.assertEqual(self.get_agent().agent.state, AgentState.TERMINATED)

    def test_primary_agent_is_unique_per_workspace_conversation(self):
        self.create_agent()
        duplicate = Agent(AgentContract(
            AgentId("agent-duplicate"), self.workspace_id, TabId("tab-2"),
            self.conversation_id,
        ), created_at=self.now, updated_at=self.now)
        with self.assertRaises(sqlite3.IntegrityError):
            self.create_agent(duplicate)
        self.assertIsNone(self.get_agent(AgentId("agent-duplicate")))

    def test_subordinate_agent_requires_existing_parent_in_same_scope(self):
        self.create_agent()
        subordinate_contract = AgentContract(
            AgentId("agent-child"), self.workspace_id, self.tab_id,
            self.conversation_id, ("context.read",), is_primary=False,
            parent_agent_id=self.contract.agent_id,
        )
        subordinate = Agent(subordinate_contract, created_at=self.now, updated_at=self.now)
        self.create_agent(subordinate)
        with self.database.transaction() as unit_of_work:
            records = unit_of_work.list_agents_for_conversation(
                self.workspace_id, self.tab_id, self.conversation_id,
            )
        self.assertEqual([item.agent.contract.agent_id for item in records], [
            self.contract.agent_id, subordinate_contract.agent_id,
        ])

    def test_subordinate_agent_cannot_cross_conversation_scope(self):
        self.create_agent()
        invalid = Agent(AgentContract(
            AgentId("agent-child"), self.workspace_id, self.tab_id,
            ConversationId("other-conversation"), is_primary=False,
            parent_agent_id=self.contract.agent_id,
        ), created_at=self.now, updated_at=self.now)
        with self.assertRaises(ValueError):
            self.create_agent(invalid)
        self.assertIsNone(self.get_agent(AgentId("agent-child")))

    def test_agent_event_scope_and_sequence_must_match(self):
        wrong_scope = DomainEvent.now(
            event_type="agent.created", sequence=1, payload={},
            workspace_id=self.workspace_id, tab_id=self.tab_id,
            conversation_id=ConversationId("other-conversation"),
            agent_id=self.contract.agent_id,
        )
        with self.assertRaises(ValueError):
            with self.database.transaction() as unit_of_work:
                unit_of_work.create_agent(self.agent, wrong_scope)
        wrong_sequence = DomainEvent.now(
            event_type="agent.created", sequence=2, payload={"state": "dormant", "version": 1},
            workspace_id=self.workspace_id, tab_id=self.tab_id,
            conversation_id=self.conversation_id, agent_id=self.contract.agent_id,
        )
        with self.assertRaises(ValueError):
            with self.database.transaction() as unit_of_work:
                unit_of_work.create_agent(self.agent, wrong_sequence)
        self.assertIsNone(self.get_agent())

    def test_failed_outbox_enqueue_rolls_back_agent_and_event(self):
        with self.assertRaises(ValueError):
            self.create_agent(destinations=("",))
        self.assertIsNone(self.get_agent())
        with self.database.transaction() as unit_of_work:
            event_count = unit_of_work.connection.execute(
                "SELECT COUNT(*) AS count FROM events WHERE agent_id = ?",
                (str(self.contract.agent_id),),
            ).fetchone()["count"]
        self.assertEqual(event_count, 0)


if __name__ == "__main__":
    unittest.main()
