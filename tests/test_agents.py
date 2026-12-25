import unittest
from datetime import datetime, timedelta, timezone

from age_new.domain import (
    Agent, AgentContract, AgentId, AgentState, AgentTransitionCause,
    ConversationId, TabId, TaskId, WorkspaceId,
)


class AgentLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime.now(timezone.utc)
        self.contract = AgentContract(
            agent_id=AgentId("agent-1"),
            workspace_id=WorkspaceId("workspace-1"),
            tab_id=TabId("tab-1"),
            conversation_id=ConversationId("conversation-1"),
            capability_refs=("conversation.reply", "context.read"),
        )
        self.agent = Agent(self.contract, created_at=self.now, updated_at=self.now)

    def test_conversation_creates_dormant_agent_not_active_worker(self):
        self.assertEqual(self.agent.state, AgentState.DORMANT)
        self.assertEqual(self.agent.version, 1)

    def test_only_explicit_task_assignment_activates_agent(self):
        with self.assertRaises(ValueError):
            self.agent.transition(
                AgentState.ACTIVE, cause=AgentTransitionCause.TASK_ASSIGNED,
            )
        active = self.agent.transition(
            AgentState.ACTIVE,
            cause=AgentTransitionCause.TASK_ASSIGNED,
            task_id=TaskId("task-1"),
            at=self.now + timedelta(seconds=1),
        )
        self.assertEqual(active.state, AgentState.ACTIVE)
        self.assertEqual(active.version, 2)
        self.assertEqual(active.contract, self.contract)

    def test_task_completion_or_wait_returns_agent_to_dormant(self):
        active = self.agent.transition(
            AgentState.ACTIVE,
            cause=AgentTransitionCause.TASK_ASSIGNED,
            task_id=TaskId("task-1"),
            at=self.now + timedelta(seconds=1),
        )
        dormant = active.transition(
            AgentState.DORMANT,
            cause=AgentTransitionCause.TASK_WAITING,
            task_id=TaskId("task-1"),
            at=self.now + timedelta(seconds=2),
        )
        self.assertEqual(dormant.state, AgentState.DORMANT)
        self.assertEqual(dormant.version, 3)

    def test_task_block_and_unblock_have_explicit_transitions(self):
        active = self.agent.transition(
            AgentState.ACTIVE,
            cause=AgentTransitionCause.TASK_ASSIGNED,
            task_id=TaskId("task-1"),
        )
        blocked = active.transition(
            AgentState.BLOCKED, cause=AgentTransitionCause.TASK_BLOCKED,
            task_id=TaskId("task-1"),
        )
        dormant = blocked.transition(
            AgentState.DORMANT, cause=AgentTransitionCause.TASK_UNBLOCKED,
            task_id=TaskId("task-1"),
        )
        self.assertEqual(dormant.state, AgentState.DORMANT)

    def test_tab_close_suspends_agent_without_mutating_task_identity(self):
        active = self.agent.transition(
            AgentState.ACTIVE,
            cause=AgentTransitionCause.TASK_ASSIGNED,
            task_id=TaskId("task-1"),
        )
        suspended = active.transition(
            AgentState.SUSPENDED, cause=AgentTransitionCause.TAB_CLOSED,
        )
        self.assertEqual(suspended.state, AgentState.SUSPENDED)
        self.assertEqual(suspended.contract.conversation_id, self.contract.conversation_id)
        resumed = suspended.transition(
            AgentState.DORMANT, cause=AgentTransitionCause.TAB_REOPENED,
        )
        self.assertEqual(resumed.state, AgentState.DORMANT)

    def test_termination_requires_task_runtime_ownership_reconciliation(self):
        with self.assertRaises(ValueError):
            self.agent.transition(
                AgentState.TERMINATED,
                cause=AgentTransitionCause.AGENT_TERMINATED,
            )
        terminated = self.agent.transition(
            AgentState.TERMINATED,
            cause=AgentTransitionCause.AGENT_TERMINATED,
            task_ownership_reconciled=True,
        )
        self.assertEqual(terminated.state, AgentState.TERMINATED)
        with self.assertRaises(ValueError):
            terminated.transition(
                AgentState.DORMANT, cause=AgentTransitionCause.TAB_REOPENED,
            )

    def test_active_agent_cannot_terminate_before_task_ownership_is_reconciled(self):
        active = self.agent.transition(
            AgentState.ACTIVE,
            cause=AgentTransitionCause.TASK_ASSIGNED,
            task_id=TaskId("task-1"),
        )
        with self.assertRaises(ValueError):
            active.transition(
                AgentState.TERMINATED,
                cause=AgentTransitionCause.AGENT_TERMINATED,
                task_ownership_reconciled=True,
            )

    def test_transition_cause_and_timestamp_are_validated(self):
        with self.assertRaises(ValueError):
            self.agent.transition(
                AgentState.ACTIVE,
                cause=AgentTransitionCause.TAB_REOPENED,
                task_id=TaskId("task-1"),
            )
        with self.assertRaises(ValueError):
            self.agent.transition(
                AgentState.SUSPENDED,
                cause=AgentTransitionCause.TAB_CLOSED,
                at=self.now - timedelta(seconds=1),
            )

    def test_agent_contract_enforces_primary_and_subordinate_identity(self):
        with self.assertRaises(ValueError):
            AgentContract(
                AgentId("agent-primary"), WorkspaceId("workspace-1"),
                TabId("tab-1"), ConversationId("conversation-1"),
                is_primary=True, parent_agent_id=AgentId("parent"),
            )
        with self.assertRaises(ValueError):
            AgentContract(
                AgentId("agent-sub"), WorkspaceId("workspace-1"),
                TabId("tab-1"), ConversationId("conversation-1"),
                is_primary=False,
            )
        subordinate = AgentContract(
            AgentId("agent-sub"), WorkspaceId("workspace-1"),
            TabId("tab-1"), ConversationId("conversation-1"),
            is_primary=False, parent_agent_id=AgentId("agent-1"),
        )
        self.assertEqual(subordinate.parent_agent_id, AgentId("agent-1"))

    def test_capabilities_are_unique_and_not_authorization_grants(self):
        with self.assertRaises(ValueError):
            AgentContract(
                AgentId("agent-2"), WorkspaceId("workspace-1"),
                TabId("tab-1"), ConversationId("conversation-1"),
                capability_refs=("context.read", "context.read"),
            )
        self.assertEqual(self.contract.capability_refs, ("conversation.reply", "context.read"))


if __name__ == "__main__":
    unittest.main()
