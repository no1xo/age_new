"""Durable Agent identity and lifecycle records."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import json
import sqlite3

from age_new.domain.agents import Agent, AgentContract, AgentState, AgentTransitionCause
from age_new.domain.ids import AgentId, ConversationId, TabId, TaskId, WorkspaceId


class AgentConcurrencyConflict(RuntimeError):
    """The stored Agent version differs from the caller's expected version."""


@dataclass(frozen=True, slots=True)
class AgentRecord:
    agent: Agent
    version: int


class AgentRepository:
    """Internal repository; public writes are exposed through SQLiteUnitOfWork."""

    @staticmethod
    def _require_transaction(connection: sqlite3.Connection) -> None:
        if not connection.in_transaction:
            raise RuntimeError("Agent writes require an active unit-of-work transaction")

    @staticmethod
    def _validate_parent(connection: sqlite3.Connection, contract: AgentContract) -> None:
        if contract.parent_agent_id is None:
            return
        parent = AgentRepository().get(connection, contract.parent_agent_id)
        if parent is None:
            raise ValueError("subordinate Agent parent must already exist")
        parent_contract = parent.agent.contract
        if (
            parent_contract.workspace_id != contract.workspace_id
            or parent_contract.tab_id != contract.tab_id
            or parent_contract.conversation_id != contract.conversation_id
        ):
            raise ValueError("parent and subordinate Agents must share workspace, tab, and conversation scope")
        if parent.agent.state is AgentState.TERMINATED:
            raise ValueError("a terminated Agent cannot own subordinate Agents")

    @staticmethod
    def _serialize_capabilities(contract: AgentContract) -> str:
        return json.dumps(
            list(contract.capability_refs),
            ensure_ascii=False,
            separators=(",", ":"),
        )

    @classmethod
    def _values(cls, agent: Agent) -> tuple[object, ...]:
        contract = agent.contract
        return (
            str(contract.agent_id),
            str(contract.workspace_id),
            str(contract.tab_id),
            str(contract.conversation_id),
            agent.state.value,
            cls._serialize_capabilities(contract),
            int(contract.is_primary),
            str(contract.parent_agent_id) if contract.parent_agent_id else None,
            agent.created_at.isoformat(),
            agent.updated_at.isoformat(),
        )

    def create(self, connection: sqlite3.Connection, agent: Agent) -> AgentRecord:
        self._require_transaction(connection)
        if not isinstance(agent, Agent):
            raise TypeError("agent must be Agent")
        if agent.state is not AgentState.DORMANT or agent.version != 1:
            raise ValueError("new durable Agents must start DORMANT at version 1")
        self._validate_parent(connection, agent.contract)
        connection.execute(
            """
            INSERT INTO agents (
                agent_id, workspace_id, tab_id, conversation_id, state,
                capability_refs_json, is_primary, parent_agent_id,
                created_at, updated_at, version
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
            """,
            self._values(agent),
        )
        return AgentRecord(agent=agent, version=1)

    def update(
        self,
        connection: sqlite3.Connection,
        agent: Agent,
        *,
        expected_version: int,
        cause: AgentTransitionCause,
        task_id: TaskId | None = None,
        task_ownership_reconciled: bool = False,
    ) -> AgentRecord:
        self._require_transaction(connection)
        if not isinstance(agent, Agent):
            raise TypeError("agent must be Agent")
        if isinstance(expected_version, bool) or not isinstance(expected_version, int) or expected_version < 1:
            raise ValueError("expected_version must be a positive integer")
        current = self.get(connection, agent.contract.agent_id)
        if current is None:
            raise KeyError("Agent does not exist")
        if current.version != expected_version:
            raise AgentConcurrencyConflict(
                f"Agent version conflict: expected {expected_version}, found {current.version}"
            )
        if agent.version != expected_version + 1:
            raise ValueError("updated Agent version must increment exactly once")
        if agent.contract != current.agent.contract or agent.created_at != current.agent.created_at:
            raise ValueError("Agent identity, scope, capabilities, parent, and creation time are immutable")
        if agent.updated_at < current.agent.updated_at:
            raise ValueError("Agent updated_at cannot move backwards")

        if agent.state is AgentState.TERMINATED:
            active_children = connection.execute(
                "SELECT COUNT(*) AS count FROM agents WHERE parent_agent_id = ? AND state <> 'terminated'",
                (str(agent.contract.agent_id),),
            ).fetchone()["count"]
            if active_children:
                raise ValueError("subordinate Agents must be terminated before their parent")

        expected = current.agent.transition(
            agent.state,
            cause=cause,
            at=agent.updated_at,
            task_id=task_id,
            task_ownership_reconciled=task_ownership_reconciled,
        )
        if expected != agent:
            raise ValueError("Agent update does not match the validated lifecycle transition")

        cursor = connection.execute(
            """
            UPDATE agents
            SET state = ?, updated_at = ?, version = version + 1
            WHERE agent_id = ? AND version = ?
            """,
            (agent.state.value, agent.updated_at.isoformat(), str(agent.contract.agent_id), expected_version),
        )
        if cursor.rowcount != 1:
            raise AgentConcurrencyConflict("Agent changed during update")
        return AgentRecord(agent=agent, version=expected_version + 1)

    def get(self, connection: sqlite3.Connection, agent_id: AgentId) -> AgentRecord | None:
        if not isinstance(agent_id, AgentId):
            raise TypeError("agent_id must be AgentId")
        row = connection.execute(
            "SELECT * FROM agents WHERE agent_id = ?", (str(agent_id),)
        ).fetchone()
        if row is None:
            return None
        contract = AgentContract(
            agent_id=AgentId(row["agent_id"]),
            workspace_id=WorkspaceId(row["workspace_id"]),
            tab_id=TabId(row["tab_id"]),
            conversation_id=ConversationId(row["conversation_id"]),
            capability_refs=tuple(json.loads(row["capability_refs_json"])),
            is_primary=bool(row["is_primary"]),
            parent_agent_id=AgentId(row["parent_agent_id"]) if row["parent_agent_id"] else None,
        )
        agent = Agent(
            contract=contract,
            state=AgentState(row["state"]),
            version=row["version"],
            created_at=datetime.fromisoformat(row["created_at"]),
            updated_at=datetime.fromisoformat(row["updated_at"]),
        )
        return AgentRecord(agent=agent, version=row["version"])

    def find_primary_for_conversation(
        self,
        connection: sqlite3.Connection,
        workspace_id: WorkspaceId,
        conversation_id: ConversationId,
    ) -> AgentRecord | None:
        if not isinstance(workspace_id, WorkspaceId):
            raise TypeError("workspace_id must be WorkspaceId")
        if not isinstance(conversation_id, ConversationId):
            raise TypeError("conversation_id must be ConversationId")
        row = connection.execute(
            """
            SELECT agent_id FROM agents
            WHERE workspace_id = ? AND conversation_id = ?
              AND is_primary = 1 AND state <> 'terminated'
            """,
            (str(workspace_id), str(conversation_id)),
        ).fetchone()
        return self.get(connection, AgentId(row["agent_id"])) if row is not None else None

    def list_for_conversation(
        self,
        connection: sqlite3.Connection,
        workspace_id: WorkspaceId,
        tab_id: TabId,
        conversation_id: ConversationId,
    ) -> tuple[AgentRecord, ...]:
        if not isinstance(workspace_id, WorkspaceId):
            raise TypeError("workspace_id must be WorkspaceId")
        if not isinstance(tab_id, TabId):
            raise TypeError("tab_id must be TabId")
        if not isinstance(conversation_id, ConversationId):
            raise TypeError("conversation_id must be ConversationId")
        rows = connection.execute(
            """
            SELECT agent_id FROM agents
            WHERE workspace_id = ? AND tab_id = ? AND conversation_id = ?
            ORDER BY is_primary DESC, created_at, agent_id
            """,
            (str(workspace_id), str(tab_id), str(conversation_id)),
        ).fetchall()
        return tuple(
            record
            for row in rows
            if (record := self.get(connection, AgentId(row["agent_id"]))) is not None
        )


    def list_for_tab(
        self,
        connection: sqlite3.Connection,
        workspace_id: WorkspaceId,
        tab_id: TabId,
    ) -> tuple[AgentRecord, ...]:
        if not isinstance(workspace_id, WorkspaceId):
            raise TypeError("workspace_id must be WorkspaceId")
        if not isinstance(tab_id, TabId):
            raise TypeError("tab_id must be TabId")
        rows = connection.execute(
            """
            SELECT agent_id FROM agents
            WHERE workspace_id = ? AND tab_id = ?
            ORDER BY is_primary DESC, created_at, agent_id
            """,
            (str(workspace_id), str(tab_id)),
        ).fetchall()
        return tuple(
            record
            for row in rows
            if (record := self.get(connection, AgentId(row["agent_id"]))) is not None
        )
