"""On-demand logical Agent identity and lifecycle contracts."""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from enum import StrEnum

from .ids import AgentId, ConversationId, TaskId, TabId, WorkspaceId


class AgentState(StrEnum):
    DORMANT = "dormant"
    ACTIVE = "active"
    BLOCKED = "blocked"
    SUSPENDED = "suspended"
    TERMINATED = "terminated"


class AgentTransitionCause(StrEnum):
    TASK_ASSIGNED = "task_assigned"
    TASK_FINISHED = "task_finished"
    TASK_WAITING = "task_waiting"
    TASK_DETACHED = "task_detached"
    TASK_BLOCKED = "task_blocked"
    TASK_UNBLOCKED = "task_unblocked"
    TASK_REQUEUED = "task_requeued"
    TASK_LEASE_EXPIRED = "task_lease_expired"
    TAB_CLOSED = "tab_closed"
    TAB_REOPENED = "tab_reopened"
    AGENT_TERMINATED = "agent_terminated"


_TASK_TRANSITION_CAUSES = frozenset({
    AgentTransitionCause.TASK_ASSIGNED,
    AgentTransitionCause.TASK_FINISHED,
    AgentTransitionCause.TASK_WAITING,
    AgentTransitionCause.TASK_DETACHED,
    AgentTransitionCause.TASK_BLOCKED,
    AgentTransitionCause.TASK_UNBLOCKED,
    AgentTransitionCause.TASK_REQUEUED,
    AgentTransitionCause.TASK_LEASE_EXPIRED,
})


_ALLOWED_TRANSITIONS: dict[
    tuple[AgentState, AgentState], frozenset[AgentTransitionCause]
] = {
    (AgentState.DORMANT, AgentState.ACTIVE): frozenset(
        {AgentTransitionCause.TASK_ASSIGNED}
    ),
    (AgentState.ACTIVE, AgentState.DORMANT): frozenset({
        AgentTransitionCause.TASK_FINISHED,
        AgentTransitionCause.TASK_WAITING,
        AgentTransitionCause.TASK_DETACHED,
        AgentTransitionCause.TASK_REQUEUED,
        AgentTransitionCause.TASK_LEASE_EXPIRED,
    }),
    (AgentState.ACTIVE, AgentState.BLOCKED): frozenset(
        {AgentTransitionCause.TASK_BLOCKED}
    ),
    (AgentState.BLOCKED, AgentState.DORMANT): frozenset({
        AgentTransitionCause.TASK_UNBLOCKED,
        AgentTransitionCause.TASK_WAITING,
        AgentTransitionCause.TASK_FINISHED,
    }),
    (AgentState.DORMANT, AgentState.SUSPENDED): frozenset(
        {AgentTransitionCause.TAB_CLOSED}
    ),
    (AgentState.ACTIVE, AgentState.SUSPENDED): frozenset(
        {AgentTransitionCause.TAB_CLOSED}
    ),
    (AgentState.BLOCKED, AgentState.SUSPENDED): frozenset(
        {AgentTransitionCause.TAB_CLOSED}
    ),
    (AgentState.SUSPENDED, AgentState.DORMANT): frozenset(
        {AgentTransitionCause.TAB_REOPENED}
    ),
    (AgentState.DORMANT, AgentState.TERMINATED): frozenset(
        {AgentTransitionCause.AGENT_TERMINATED}
    ),
    (AgentState.BLOCKED, AgentState.TERMINATED): frozenset(
        {AgentTransitionCause.AGENT_TERMINATED}
    ),
    (AgentState.SUSPENDED, AgentState.TERMINATED): frozenset(
        {AgentTransitionCause.AGENT_TERMINATED}
    ),
}


@dataclass(frozen=True, slots=True)
class AgentContract:
    """Conversation-scoped logical identity; capabilities are declarations, not grants."""

    agent_id: AgentId
    workspace_id: WorkspaceId
    tab_id: TabId
    conversation_id: ConversationId
    capability_refs: tuple[str, ...] = ()
    is_primary: bool = True
    parent_agent_id: AgentId | None = None

    def __post_init__(self) -> None:
        for name, expected in (
            ("agent_id", AgentId),
            ("workspace_id", WorkspaceId),
            ("tab_id", TabId),
            ("conversation_id", ConversationId),
        ):
            if not isinstance(getattr(self, name), expected):
                raise TypeError(f"{name} must be {expected.__name__}")
        if not isinstance(self.is_primary, bool):
            raise TypeError("is_primary must be bool")
        if self.parent_agent_id is not None and not isinstance(self.parent_agent_id, AgentId):
            raise TypeError("parent_agent_id must be AgentId or None")
        if self.parent_agent_id == self.agent_id:
            raise ValueError("agent cannot be its own parent")
        if self.is_primary and self.parent_agent_id is not None:
            raise ValueError("primary Agent cannot have a parent Agent")
        if not self.is_primary and self.parent_agent_id is None:
            raise ValueError("subordinate Agent requires parent_agent_id")
        capabilities = tuple(self.capability_refs)
        if any(not isinstance(item, str) or not item.strip() for item in capabilities):
            raise ValueError("capability_refs must contain non-empty strings")
        if len(capabilities) != len(set(capabilities)):
            raise ValueError("capability_refs must be unique")
        object.__setattr__(self, "capability_refs", capabilities)


@dataclass(frozen=True, slots=True)
class Agent:
    """Logical Agent lifecycle; physical workers and Task lifecycle are separate."""

    contract: AgentContract
    state: AgentState = AgentState.DORMANT
    version: int = 1
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    def __post_init__(self) -> None:
        if not isinstance(self.contract, AgentContract):
            raise TypeError("contract must be AgentContract")
        if not isinstance(self.state, AgentState):
            raise TypeError("state must be AgentState")
        if isinstance(self.version, bool) or not isinstance(self.version, int) or self.version < 1:
            raise ValueError("version must be a positive integer")
        for name in ("created_at", "updated_at"):
            value = getattr(self, name)
            if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
                raise ValueError(f"{name} must be timezone-aware")
            object.__setattr__(self, name, value.astimezone(timezone.utc))
        if self.updated_at < self.created_at:
            raise ValueError("updated_at cannot precede created_at")

    def transition(
        self,
        target: AgentState,
        *,
        cause: AgentTransitionCause,
        at: datetime | None = None,
        task_id: TaskId | None = None,
        task_ownership_reconciled: bool = False,
    ) -> Agent:
        if not isinstance(target, AgentState):
            raise TypeError("target must be AgentState")
        if not isinstance(cause, AgentTransitionCause):
            raise TypeError("cause must be AgentTransitionCause")
        if task_id is not None and not isinstance(task_id, TaskId):
            raise TypeError("task_id must be TaskId or None")
        if not isinstance(task_ownership_reconciled, bool):
            raise TypeError("task_ownership_reconciled must be bool")
        allowed_causes = _ALLOWED_TRANSITIONS.get((self.state, target))
        if allowed_causes is None or cause not in allowed_causes:
            raise ValueError(f"invalid Agent transition: {self.state.value} -> {target.value} ({cause.value})")
        if cause in _TASK_TRANSITION_CAUSES and task_id is None:
            raise ValueError("task-related Agent transitions require an explicit TaskId")
        if cause not in _TASK_TRANSITION_CAUSES and task_id is not None:
            raise ValueError("task_id is only valid for task-related Agent transitions")
        if target is AgentState.TERMINATED and not task_ownership_reconciled:
            raise ValueError("Agent termination requires Task Runtime ownership reconciliation")
        if target is not AgentState.TERMINATED and task_ownership_reconciled:
            raise ValueError("task_ownership_reconciled is only valid for termination")
        timestamp = at or datetime.now(timezone.utc)
        if timestamp.tzinfo is None or timestamp.utcoffset() is None:
            raise ValueError("transition timestamp must be timezone-aware")
        timestamp = timestamp.astimezone(timezone.utc)
        if timestamp < self.updated_at:
            raise ValueError("Agent transition timestamp cannot move backwards")
        return replace(self, state=target, version=self.version + 1, updated_at=timestamp)
