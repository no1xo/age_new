"""On-demand Agent registration, discovery, and lifecycle orchestration."""
from __future__ import annotations

from collections.abc import Iterable

from age_new.domain.agents import (
    Agent, AgentContract, AgentState, AgentTransitionCause,
)
from age_new.domain.events import DomainEvent
from age_new.domain.ids import AgentId, ConversationId, TabId, TaskId, WorkspaceId
from age_new.persistence.database import SQLiteDatabase
from age_new.persistence.agent_repository import AgentRecord


class AgentRuntimeError(RuntimeError):
    """Base error for Agent Runtime operations."""


class AgentScopeConflict(AgentRuntimeError):
    """A conversation already has a primary Agent bound to another tab scope."""


class AgentConfigurationConflict(AgentRuntimeError):
    """An existing Agent has a different immutable capability declaration."""


class AgentNotFound(AgentRuntimeError):
    """The requested logical Agent does not exist."""


class AgentRuntime:
    """Coordinates logical Agent lifecycle through the durable Unit of Work.

    This runtime does not create worker processes, poll models, or mutate Task state.
    Task ownership remains authoritative in Durable Task Runtime.
    """

    def __init__(self, database: SQLiteDatabase) -> None:
        if not callable(getattr(database, "transaction", None)):
            raise TypeError("database must provide transaction()")
        self.database = database

    @staticmethod
    def _event(
        agent: Agent,
        event_type: str,
        *,
        cause: AgentTransitionCause | None = None,
        task_id: TaskId | None = None,
        sequence: int | None = None,
    ) -> DomainEvent:
        contract = agent.contract
        payload = {
            "state": agent.state.value,
            "version": agent.version,
        }
        if cause is not None:
            payload["cause"] = cause.value
        return DomainEvent.now(
            event_type=event_type,
            sequence=sequence if sequence is not None else agent.version,
            payload=payload,
            workspace_id=contract.workspace_id,
            tab_id=contract.tab_id,
            conversation_id=contract.conversation_id,
            agent_id=contract.agent_id,
            task_id=task_id,
        )

    @staticmethod
    def _capabilities(values: Iterable[str]) -> tuple[str, ...]:
        if isinstance(values, str):
            raise TypeError("capability_refs must be an iterable of capability identifiers")
        return tuple(values)

    def ensure_primary_agent(
        self,
        workspace_id: WorkspaceId,
        tab_id: TabId,
        conversation_id: ConversationId,
        *,
        capability_refs: Iterable[str] = (),
        outbox_destinations: tuple[str, ...] = (),
    ) -> AgentRecord:
        if not isinstance(tab_id, TabId):
            raise TypeError("tab_id must be TabId")
        capabilities = self._capabilities(capability_refs)
        with self.database.transaction() as unit_of_work:
            return self.ensure_primary_agent_in_unit(
                unit_of_work, workspace_id, tab_id, conversation_id,
                capability_refs=capabilities,
                outbox_destinations=outbox_destinations,
            )

    def ensure_primary_agent_in_unit(
        self,
        unit_of_work,
        workspace_id: WorkspaceId,
        tab_id: TabId,
        conversation_id: ConversationId,
        *,
        capability_refs: Iterable[str] = (),
        outbox_destinations: tuple[str, ...] = (),
    ) -> AgentRecord:
        """Ensure the primary Agent inside a caller-owned atomic transaction."""
        if not isinstance(tab_id, TabId):
            raise TypeError("tab_id must be TabId")
        capabilities = self._capabilities(capability_refs)
        existing = unit_of_work.find_primary_agent(workspace_id, conversation_id)
        if existing is not None:
            contract = existing.agent.contract
            if contract.tab_id != tab_id:
                raise AgentScopeConflict(
                    "conversation already has a primary Agent bound to another tab"
                )
            if contract.capability_refs != capabilities:
                raise AgentConfigurationConflict(
                    "primary Agent capability declarations are immutable"
                )
            if existing.agent.state is AgentState.SUSPENDED:
                resumed = existing.agent.transition(
                    AgentState.DORMANT,
                    cause=AgentTransitionCause.TAB_REOPENED,
                )
                event = self._event(
                    resumed, "agent.state_changed",
                    cause=AgentTransitionCause.TAB_REOPENED,
                )
                return unit_of_work.update_agent(
                    resumed, event, expected_version=existing.version,
                    cause=AgentTransitionCause.TAB_REOPENED,
                    outbox_destinations=outbox_destinations,
                )
            return existing

        contract = AgentContract(
            agent_id=AgentId.new(),
            workspace_id=workspace_id,
            tab_id=tab_id,
            conversation_id=conversation_id,
            capability_refs=capabilities,
            is_primary=True,
        )
        agent = Agent(contract)
        event = self._event(agent, "agent.created")
        return unit_of_work.create_agent(
            agent, event, outbox_destinations=outbox_destinations,
        )
    def create_subordinate_agent(
        self,
        parent_agent_id: AgentId,
        *,
        agent_id: AgentId,
        capability_refs: Iterable[str] = (),
        outbox_destinations: tuple[str, ...] = (),
    ) -> AgentRecord:
        if not isinstance(agent_id, AgentId):
            raise TypeError("agent_id must be AgentId")
        capabilities = self._capabilities(capability_refs)
        with self.database.transaction() as unit_of_work:
            parent = unit_of_work.get_agent(parent_agent_id)
            if parent is None:
                raise AgentNotFound("parent Agent does not exist")
            if parent.agent.state is AgentState.TERMINATED:
                raise AgentRuntimeError("terminated Agent cannot create subordinate Agents")
            parent_contract = parent.agent.contract
            contract = AgentContract(
                agent_id=agent_id,
                workspace_id=parent_contract.workspace_id,
                tab_id=parent_contract.tab_id,
                conversation_id=parent_contract.conversation_id,
                capability_refs=capabilities,
                is_primary=False,
                parent_agent_id=parent_agent_id,
            )
            existing = unit_of_work.get_agent(agent_id)
            if existing is not None:
                if existing.agent.contract != contract:
                    raise AgentConfigurationConflict(
                        "agent_id already exists with a different immutable contract"
                    )
                return existing
            agent = Agent(contract)
            return unit_of_work.create_agent(
                agent, self._event(agent, "agent.created"),
                outbox_destinations=outbox_destinations,
            )

    def get_agent(self, agent_id: AgentId) -> AgentRecord:
        with self.database.transaction() as unit_of_work:
            record = unit_of_work.get_agent(agent_id)
        if record is None:
            raise AgentNotFound("Agent does not exist")
        return record

    def list_agents(
        self,
        workspace_id: WorkspaceId,
        tab_id: TabId,
        conversation_id: ConversationId,
    ) -> tuple[AgentRecord, ...]:
        with self.database.transaction() as unit_of_work:
            return unit_of_work.list_agents_for_conversation(
                workspace_id, tab_id, conversation_id,
            )

    def activate_for_task(
        self,
        agent_id: AgentId,
        task_id: TaskId,
        *,
        outbox_destinations: tuple[str, ...] = (),
    ) -> AgentRecord:
        return self._transition_for_task(
            agent_id, task_id, AgentState.ACTIVE,
            AgentTransitionCause.TASK_ASSIGNED, outbox_destinations,
        )

    def return_to_dormant(
        self,
        agent_id: AgentId,
        task_id: TaskId,
        *,
        cause: AgentTransitionCause,
        outbox_destinations: tuple[str, ...] = (),
    ) -> AgentRecord:
        if cause not in {
            AgentTransitionCause.TASK_FINISHED,
            AgentTransitionCause.TASK_WAITING,
            AgentTransitionCause.TASK_DETACHED,
        }:
            raise ValueError("return_to_dormant requires a task-finished, task-waiting, or task-detached cause")
        return self._transition_for_task(
            agent_id, task_id, AgentState.DORMANT, cause, outbox_destinations,
        )

    def _transition_for_task(
        self,
        agent_id: AgentId,
        task_id: TaskId,
        target: AgentState,
        cause: AgentTransitionCause,
        outbox_destinations: tuple[str, ...],
    ) -> AgentRecord:
        with self.database.transaction() as unit_of_work:
            current = unit_of_work.get_agent(agent_id)
            if current is None:
                raise AgentNotFound("Agent does not exist")
            updated = current.agent.transition(
                target, cause=cause, task_id=task_id,
            )
            event = self._event(
                updated, "agent.state_changed", cause=cause, task_id=task_id,
                sequence=unit_of_work.next_task_event_sequence(task_id),
            )
            return unit_of_work.update_agent(
                updated, event, expected_version=current.version,
                cause=cause, task_id=task_id,
                outbox_destinations=outbox_destinations,
            )


    def suspend_tab_agents_in_unit(
        self,
        unit_of_work,
        workspace_id: WorkspaceId,
        tab_id: TabId,
        *,
        outbox_destinations: tuple[str, ...] = (),
    ) -> tuple[AgentRecord, ...]:
        """Suspend every non-terminal logical Agent owned by one immutable tab scope."""
        if not isinstance(tab_id, TabId):
            raise TypeError("tab_id must be TabId")
        records = unit_of_work.list_agents_for_tab(workspace_id, tab_id)
        updated_records = []
        for current in records:
            if current.agent.state not in {
                AgentState.DORMANT, AgentState.ACTIVE, AgentState.BLOCKED,
            }:
                continue
            updated = current.agent.transition(
                AgentState.SUSPENDED, cause=AgentTransitionCause.TAB_CLOSED,
            )
            event = self._event(
                updated, "agent.state_changed",
                cause=AgentTransitionCause.TAB_CLOSED,
            )
            updated_records.append(unit_of_work.update_agent(
                updated, event, expected_version=current.version,
                cause=AgentTransitionCause.TAB_CLOSED,
                outbox_destinations=outbox_destinations,
            ))
        return tuple(updated_records)

    def suspend_tab_agents(
        self,
        workspace_id: WorkspaceId,
        tab_id: TabId,
        *,
        outbox_destinations: tuple[str, ...] = (),
    ) -> tuple[AgentRecord, ...]:
        with self.database.transaction() as unit_of_work:
            return self.suspend_tab_agents_in_unit(
                unit_of_work, workspace_id, tab_id,
                outbox_destinations=outbox_destinations,
            )

    def suspend_conversation_agents(
        self,
        workspace_id: WorkspaceId,
        tab_id: TabId,
        conversation_id: ConversationId,
        *,
        outbox_destinations: tuple[str, ...] = (),
    ) -> tuple[AgentRecord, ...]:
        with self.database.transaction() as unit_of_work:
            records = unit_of_work.list_agents_for_conversation(
                workspace_id, tab_id, conversation_id,
            )
            updated_records = []
            for current in records:
                if current.agent.state not in {
                    AgentState.DORMANT, AgentState.ACTIVE, AgentState.BLOCKED,
                }:
                    continue
                updated = current.agent.transition(
                    AgentState.SUSPENDED, cause=AgentTransitionCause.TAB_CLOSED,
                )
                event = self._event(
                    updated, "agent.state_changed",
                    cause=AgentTransitionCause.TAB_CLOSED,
                )
                updated_records.append(unit_of_work.update_agent(
                    updated, event, expected_version=current.version,
                    cause=AgentTransitionCause.TAB_CLOSED,
                    outbox_destinations=outbox_destinations,
                ))
            return tuple(updated_records)

    def resume_conversation_agents(
        self,
        workspace_id: WorkspaceId,
        tab_id: TabId,
        conversation_id: ConversationId,
        *,
        outbox_destinations: tuple[str, ...] = (),
    ) -> tuple[AgentRecord, ...]:
        with self.database.transaction() as unit_of_work:
            records = unit_of_work.list_agents_for_conversation(
                workspace_id, tab_id, conversation_id,
            )
            updated_records = []
            for current in records:
                if current.agent.state is not AgentState.SUSPENDED:
                    continue
                updated = current.agent.transition(
                    AgentState.DORMANT, cause=AgentTransitionCause.TAB_REOPENED,
                )
                event = self._event(
                    updated, "agent.state_changed",
                    cause=AgentTransitionCause.TAB_REOPENED,
                )
                updated_records.append(unit_of_work.update_agent(
                    updated, event, expected_version=current.version,
                    cause=AgentTransitionCause.TAB_REOPENED,
                    outbox_destinations=outbox_destinations,
                ))
            return tuple(updated_records)

    def terminate(
        self,
        agent_id: AgentId,
        *,
        task_ownership_reconciled: bool,
        outbox_destinations: tuple[str, ...] = (),
    ) -> AgentRecord:
        with self.database.transaction() as unit_of_work:
            current = unit_of_work.get_agent(agent_id)
            if current is None:
                raise AgentNotFound("Agent does not exist")
            updated = current.agent.transition(
                AgentState.TERMINATED,
                cause=AgentTransitionCause.AGENT_TERMINATED,
                task_ownership_reconciled=task_ownership_reconciled,
            )
            event = self._event(
                updated, "agent.state_changed",
                cause=AgentTransitionCause.AGENT_TERMINATED,
            )
            return unit_of_work.update_agent(
                updated, event, expected_version=current.version,
                cause=AgentTransitionCause.AGENT_TERMINATED,
                task_ownership_reconciled=task_ownership_reconciled,
                outbox_destinations=outbox_destinations,
            )
