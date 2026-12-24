"""Versioned event envelope and payload validation."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
import math
from types import MappingProxyType
from typing import TypeAlias

from .ids import (
    AgentId,
    ContextId,
    ConversationId,
    EventId,
    ExecutionSessionId,
    ModelId,
    PageId,
    TabId,
    TaskId,
    WorkspaceId,
)

JSONScalar: TypeAlias = str | int | float | bool | None
JSONValue: TypeAlias = JSONScalar | list["JSONValue"] | dict[str, "JSONValue"]


def _validate_json(value: object, path: str = "payload") -> None:
    if value is None or isinstance(value, (str, bool, int)):
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{path} contains a non-finite number")
        return
    if isinstance(value, list):
        for index, item in enumerate(value):
            _validate_json(item, f"{path}[{index}]")
        return
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise TypeError(f"{path} object keys must be strings")
            _validate_json(item, f"{path}.{key}")
        return
    raise TypeError(f"{path} contains unsupported JSON value: {type(value).__name__}")


def _freeze_json(value: JSONValue) -> JSONValue:
    if isinstance(value, dict):
        return MappingProxyType(
            {key: _freeze_json(item) for key, item in value.items()}
        )  # type: ignore[return-value]
    if isinstance(value, list):
        return tuple(_freeze_json(item) for item in value)  # type: ignore[return-value]
    return value


@dataclass(frozen=True, slots=True)
class DomainEvent:
    event_id: EventId
    event_type: str
    schema_version: int
    timestamp: datetime
    sequence: int
    payload: Mapping[str, JSONValue] | None = None
    payload_ref: str | None = None
    workspace_id: WorkspaceId | None = None
    task_id: TaskId | None = None
    agent_id: AgentId | None = None
    tab_id: TabId | None = None
    page_id: PageId | None = None
    conversation_id: ConversationId | None = None
    context_id: ContextId | None = None
    model_id: ModelId | None = None
    execution_session_id: ExecutionSessionId | None = None
    parent_event_id: EventId | None = None
    causation_id: EventId | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.event_id, EventId):
            raise TypeError("event_id must be EventId")
        if not isinstance(self.event_type, str) or not self.event_type.strip():
            raise ValueError("event_type must be non-empty")
        if (
            isinstance(self.schema_version, bool)
            or not isinstance(self.schema_version, int)
            or self.schema_version < 1
        ):
            raise ValueError("schema_version must be an integer >= 1")
        if (
            isinstance(self.sequence, bool)
            or not isinstance(self.sequence, int)
            or self.sequence < 1
        ):
            raise ValueError("sequence must be an integer >= 1")
        if self.timestamp.tzinfo is None or self.timestamp.utcoffset() is None:
            raise ValueError("timestamp must be timezone-aware")
        object.__setattr__(self, "timestamp", self.timestamp.astimezone(timezone.utc))

        if (self.payload is None) == (self.payload_ref is None):
            raise ValueError("provide exactly one of payload or payload_ref")
        if self.payload_ref is not None and not self.payload_ref.strip():
            raise ValueError("payload_ref must be non-empty")
        if self.payload is not None:
            copied = dict(self.payload)
            _validate_json(copied)
            object.__setattr__(self, "payload", _freeze_json(copied))

        expected = {
            "workspace_id": WorkspaceId,
            "task_id": TaskId,
            "agent_id": AgentId,
            "tab_id": TabId,
            "page_id": PageId,
            "conversation_id": ConversationId,
            "context_id": ContextId,
            "model_id": ModelId,
            "execution_session_id": ExecutionSessionId,
            "parent_event_id": EventId,
            "causation_id": EventId,
        }
        for name, kind in expected.items():
            value = getattr(self, name)
            if value is not None and not isinstance(value, kind):
                raise TypeError(f"{name} must be {kind.__name__}")

    @classmethod
    def now(
        cls,
        *,
        event_type: str,
        sequence: int,
        payload: Mapping[str, JSONValue] | None = None,
        payload_ref: str | None = None,
        **identities: object,
    ) -> DomainEvent:
        return cls(
            event_id=EventId.new(),
            event_type=event_type,
            schema_version=1,
            timestamp=datetime.now(timezone.utc),
            sequence=sequence,
            payload=payload,
            payload_ref=payload_ref,
            **identities,  # type: ignore[arg-type]
        )
