"""Typed Context Graph contracts with explicit scope and provenance boundaries."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from enum import StrEnum

from .evidence import EvidenceGrade
from .ids import (
    AgentId,
    GraphEdgeId,
    GraphNodeId,
    OpaqueId,
    TaskId,
    WorkspaceId,
)


class ScopeType(StrEnum):
    AGENT_LOCAL = "agent_local"
    TASK = "task"
    WORKSPACE = "workspace"
    GLOBAL = "global"


@dataclass(frozen=True, slots=True)
class ScopeRef:
    """A scope reference; non-global scopes require their matching typed owner ID."""

    scope_type: ScopeType
    scope_id: OpaqueId | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.scope_type, ScopeType):
            raise TypeError("scope_type must be ScopeType")
        expected = {
            ScopeType.AGENT_LOCAL: AgentId,
            ScopeType.TASK: TaskId,
            ScopeType.WORKSPACE: WorkspaceId,
            ScopeType.GLOBAL: None,
        }[self.scope_type]
        if expected is None:
            if self.scope_id is not None:
                raise ValueError("global scope cannot carry a scope_id")
        elif not isinstance(self.scope_id, expected):
            raise TypeError(
                f"{self.scope_type.value} scope requires {expected.__name__}"
            )


class GraphNodeType(StrEnum):
    USER = "User"
    WORKSPACE = "Workspace"
    GOAL = "Goal"
    TASK = "Task"
    AGENT = "Agent"
    BROWSER_TAB = "BrowserTab"
    PAGE = "Page"
    CONVERSATION = "Conversation"
    CONTEXT = "Context"
    MODEL = "Model"
    EVENT = "Event"
    OBSERVATION = "Observation"
    TOOL_INVOCATION = "ToolInvocation"
    EXECUTION_SESSION = "ExecutionSession"
    EVIDENCE = "Evidence"
    ARTIFACT = "Artifact"
    MEMORY_RECORD = "MemoryRecord"


class GraphEdgeType(StrEnum):
    BELONGS_TO = "belongs_to"
    DERIVED_FROM = "derived_from"
    OBSERVED_IN = "observed_in"
    ASSIGNED_TO = "assigned_to"
    DEPENDS_ON = "depends_on"
    CAUSED_BY = "caused_by"
    SUPPORTS = "supports"
    CONTRADICTS = "contradicts"
    REFERENCES = "references"
    PRODUCED = "produced"


class GraphLifecycleState(StrEnum):
    ACTIVE = "active"
    SUPERSEDED = "superseded"
    RETRACTED = "retracted"
    TOMBSTONED = "tombstoned"


def _normalize_aware(value: datetime, name: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must be a timezone-aware datetime")
    return value.astimezone(timezone.utc)


def _validate_interval(valid_from: datetime | None, valid_until: datetime | None) -> None:
    if valid_from is not None and valid_until is not None and valid_until < valid_from:
        raise ValueError("valid_until cannot precede valid_from")


@dataclass(frozen=True, slots=True)
class GraphNode:
    node_id: GraphNodeId
    node_type: GraphNodeType
    schema_version: int
    canonical_ref: str
    scope: ScopeRef
    created_at: datetime
    observed_at: datetime
    valid_from: datetime | None = None
    valid_until: datetime | None = None
    lifecycle_state: GraphLifecycleState = GraphLifecycleState.ACTIVE

    def __post_init__(self) -> None:
        if not isinstance(self.node_id, GraphNodeId):
            raise TypeError("node_id must be GraphNodeId")
        if not isinstance(self.node_type, GraphNodeType):
            raise TypeError("node_type must be GraphNodeType")
        if isinstance(self.schema_version, bool) or not isinstance(self.schema_version, int) or self.schema_version < 1:
            raise ValueError("schema_version must be a positive integer")
        if not isinstance(self.canonical_ref, str) or not self.canonical_ref.strip():
            raise ValueError("canonical_ref must be non-empty")
        if not isinstance(self.scope, ScopeRef):
            raise TypeError("scope must be ScopeRef")
        if not isinstance(self.lifecycle_state, GraphLifecycleState):
            raise TypeError("lifecycle_state must be GraphLifecycleState")

        object.__setattr__(self, "created_at", _normalize_aware(self.created_at, "created_at"))
        object.__setattr__(self, "observed_at", _normalize_aware(self.observed_at, "observed_at"))
        if self.valid_from is not None:
            object.__setattr__(self, "valid_from", _normalize_aware(self.valid_from, "valid_from"))
        if self.valid_until is not None:
            object.__setattr__(self, "valid_until", _normalize_aware(self.valid_until, "valid_until"))
        _validate_interval(self.valid_from, self.valid_until)


@dataclass(frozen=True, slots=True)
class GraphEdge:
    edge_id: GraphEdgeId
    edge_type: GraphEdgeType
    from_node: GraphNodeId
    to_node: GraphNodeId
    scope: ScopeRef
    schema_version: int
    observed_at: datetime
    source_ref: str
    evidence_grade: EvidenceGrade
    valid_from: datetime | None = None
    valid_until: datetime | None = None
    supersedes_edge_id: GraphEdgeId | None = None
    lifecycle_state: GraphLifecycleState = GraphLifecycleState.ACTIVE

    def __post_init__(self) -> None:
        if not isinstance(self.edge_id, GraphEdgeId):
            raise TypeError("edge_id must be GraphEdgeId")
        if not isinstance(self.edge_type, GraphEdgeType):
            raise TypeError("edge_type must be GraphEdgeType")
        if not isinstance(self.from_node, GraphNodeId) or not isinstance(self.to_node, GraphNodeId):
            raise TypeError("edge endpoints must be GraphNodeId values")
        if not isinstance(self.scope, ScopeRef):
            raise TypeError("scope must be ScopeRef")
        if isinstance(self.schema_version, bool) or not isinstance(self.schema_version, int) or self.schema_version < 1:
            raise ValueError("schema_version must be a positive integer")
        if not isinstance(self.source_ref, str) or not self.source_ref.strip():
            raise ValueError("source_ref must be non-empty provenance")
        if not isinstance(self.evidence_grade, EvidenceGrade):
            raise TypeError("evidence_grade must be EvidenceGrade")
        if not isinstance(self.lifecycle_state, GraphLifecycleState):
            raise TypeError("lifecycle_state must be GraphLifecycleState")
        if self.supersedes_edge_id is not None and not isinstance(self.supersedes_edge_id, GraphEdgeId):
            raise TypeError("supersedes_edge_id must be GraphEdgeId")

        object.__setattr__(self, "observed_at", _normalize_aware(self.observed_at, "observed_at"))
        if self.valid_from is not None:
            object.__setattr__(self, "valid_from", _normalize_aware(self.valid_from, "valid_from"))
        if self.valid_until is not None:
            object.__setattr__(self, "valid_until", _normalize_aware(self.valid_until, "valid_until"))
        _validate_interval(self.valid_from, self.valid_until)
