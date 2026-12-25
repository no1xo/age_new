"""Typed opaque identifiers for independent Age New lifecycles."""
from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Self
from uuid import uuid4

_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")


@dataclass(frozen=True, slots=True)
class OpaqueId:
    """Base for typed identifiers; values are opaque and never interchangeable."""

    value: str

    def __post_init__(self) -> None:
        if not isinstance(self.value, str) or not _ID_PATTERN.fullmatch(self.value):
            raise ValueError("identifier must be 1-128 safe, non-whitespace characters")

    @classmethod
    def new(cls) -> Self:
        return cls(str(uuid4()))

    def __str__(self) -> str:
        return self.value


@dataclass(frozen=True, slots=True)
class WorkspaceId(OpaqueId):
    pass


@dataclass(frozen=True, slots=True)
class TaskId(OpaqueId):
    pass


@dataclass(frozen=True, slots=True)
class WorkflowId(OpaqueId):
    pass


@dataclass(frozen=True, slots=True)
class AttemptId(OpaqueId):
    pass


@dataclass(frozen=True, slots=True)
class CheckpointId(OpaqueId):
    pass


@dataclass(frozen=True, slots=True)
class OperationId(OpaqueId):
    pass


@dataclass(frozen=True, slots=True)
class LeaseId(OpaqueId):
    pass


@dataclass(frozen=True, slots=True)
class ResourceId(OpaqueId):
    pass


@dataclass(frozen=True, slots=True)
class ResourceLeaseId(OpaqueId):
    pass


@dataclass(frozen=True, slots=True)
class AgentId(OpaqueId):
    pass


@dataclass(frozen=True, slots=True)
class TabId(OpaqueId):
    pass


@dataclass(frozen=True, slots=True)
class PageId(OpaqueId):
    pass


@dataclass(frozen=True, slots=True)
class BrowserSessionId(OpaqueId):
    pass


@dataclass(frozen=True, slots=True)
class BrowserActionId(OpaqueId):
    pass


@dataclass(frozen=True, slots=True)
class PolicyDecisionId(OpaqueId):
    pass


@dataclass(frozen=True, slots=True)
class ConversationId(OpaqueId):
    pass


@dataclass(frozen=True, slots=True)
class ContextId(OpaqueId):
    pass


@dataclass(frozen=True, slots=True)
class ModelId(OpaqueId):
    pass


@dataclass(frozen=True, slots=True)
class EventId(OpaqueId):
    pass


@dataclass(frozen=True, slots=True)
class ExecutionSessionId(OpaqueId):
    pass


@dataclass(frozen=True, slots=True)
class GraphNodeId(OpaqueId):
    pass


@dataclass(frozen=True, slots=True)
class GraphEdgeId(OpaqueId):
    pass


@dataclass(frozen=True, slots=True)
class ArtifactReferenceId(OpaqueId):
    pass


@dataclass(frozen=True, slots=True)
class EvidenceId(OpaqueId):
    pass


@dataclass(frozen=True, slots=True)
class MemoryId(OpaqueId):
    pass


@dataclass(frozen=True, slots=True)
class ContextQueryId(OpaqueId):
    pass


@dataclass(frozen=True, slots=True)
class ContextAssemblyId(OpaqueId):
    pass
