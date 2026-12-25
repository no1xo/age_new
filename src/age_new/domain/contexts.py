"""Context identity boundaries; host-observed identities remain explicitly typed."""
from __future__ import annotations

from dataclasses import dataclass, replace

from .ids import (
    AgentId,
    ContextId,
    ConversationId,
    ModelId,
    PageId,
    TabId,
    WorkspaceId,
)


@dataclass(frozen=True, slots=True)
class ContextIdentity:
    """A context snapshot lineage with independent tab/page/chat/model identities."""

    context_id: ContextId
    workspace_id: WorkspaceId | None = None
    tab_id: TabId | None = None
    page_id: PageId | None = None
    conversation_id: ConversationId | None = None
    agent_id: AgentId | None = None
    model_id: ModelId | None = None

    def __post_init__(self) -> None:
        expected = {
            "context_id": ContextId,
            "workspace_id": WorkspaceId,
            "tab_id": TabId,
            "page_id": PageId,
            "conversation_id": ConversationId,
            "agent_id": AgentId,
            "model_id": ModelId,
        }
        for name, kind in expected.items():
            value = getattr(self, name)
            if value is not None and not isinstance(value, kind):
                raise TypeError(f"{name} must be {kind.__name__}")

    def with_model(self, model_id: ModelId | None) -> ContextIdentity:
        """Change selected model without inventing a new context identity."""
        if model_id is not None and not isinstance(model_id, ModelId):
            raise TypeError("model_id must be ModelId or None")
        return replace(self, model_id=model_id)
