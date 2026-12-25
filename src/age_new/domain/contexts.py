"""Context identity boundaries; host-observed identities remain explicitly typed."""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timezone

from .ids import (
    AgentId,
    ContextId,
    ConversationId,
    ModelId,
    PageId,
    TabId,
    WorkspaceId,
    ContextQueryId,
    ContextAssemblyId,
    GraphNodeId,
)
from .evidence import EvidenceRef
from .graph import GraphEdge, GraphEdgeType, GraphNode, GraphNodeType, ScopeRef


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


@dataclass(frozen=True, slots=True)
class ContextRetrievalRequest:
    """Bounded retrieval request with explicit, pre-authorized scope filters."""

    query_id: ContextQueryId
    scopes: tuple[ScopeRef, ...]
    root_node_ids: tuple[GraphNodeId, ...] = ()
    query_text: str | None = None
    node_types: tuple[GraphNodeType, ...] = ()
    edge_types: tuple[GraphEdgeType, ...] = ()
    max_depth: int = 4
    max_results: int = 100
    time_budget_ms: int = 1_000
    as_of: datetime | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.query_id, ContextQueryId):
            raise TypeError("query_id must be ContextQueryId")
        scopes = tuple(self.scopes)
        if not scopes or any(not isinstance(item, ScopeRef) for item in scopes):
            raise ValueError("retrieval requires one or more typed authorized scopes")
        if len(scopes) != len(set(scopes)):
            raise ValueError("retrieval scopes must be unique")
        object.__setattr__(self, "scopes", scopes)
        roots = tuple(self.root_node_ids)
        if any(not isinstance(item, GraphNodeId) for item in roots):
            raise TypeError("root_node_ids must contain GraphNodeId values")
        if len(roots) != len(set(roots)):
            raise ValueError("root_node_ids must be unique")
        object.__setattr__(self, "root_node_ids", roots)
        if self.query_text is not None and (not isinstance(self.query_text, str) or not self.query_text.strip()):
            raise ValueError("query_text must be non-empty when supplied")
        if not roots and self.query_text is None:
            raise ValueError("retrieval requires root nodes or query_text")
        nodes = tuple(self.node_types)
        edges = tuple(self.edge_types)
        if any(not isinstance(item, GraphNodeType) for item in nodes):
            raise TypeError("node_types must contain GraphNodeType values")
        if any(not isinstance(item, GraphEdgeType) for item in edges):
            raise TypeError("edge_types must contain GraphEdgeType values")
        if len(nodes) != len(set(nodes)) or len(edges) != len(set(edges)):
            raise ValueError("node_types and edge_types must be unique")
        object.__setattr__(self, "node_types", nodes)
        object.__setattr__(self, "edge_types", edges)
        for name, value, maximum in (("max_depth", self.max_depth, 32), ("max_results", self.max_results, 1_000), ("time_budget_ms", self.time_budget_ms, 60_000)):
            if isinstance(value, bool) or not isinstance(value, int) or value < 1 or value > maximum:
                raise ValueError(f"{name} must be between 1 and {maximum}")
        if self.as_of is not None:
            if self.as_of.tzinfo is None or self.as_of.utcoffset() is None:
                raise ValueError("as_of must be timezone-aware")
            object.__setattr__(self, "as_of", self.as_of.astimezone(timezone.utc))


@dataclass(frozen=True, slots=True)
class ContextFact:
    """One retrieved graph node, its traversed edge path, and source evidence."""

    node: GraphNode
    path_edges: tuple[GraphEdge, ...] = ()
    evidence_refs: tuple[EvidenceRef, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.node, GraphNode):
            raise TypeError("node must be GraphNode")
        edges = tuple(self.path_edges)
        evidence = tuple(self.evidence_refs)
        if any(not isinstance(item, GraphEdge) for item in edges):
            raise TypeError("path_edges must contain GraphEdge values")
        if any(not isinstance(item, EvidenceRef) for item in evidence):
            raise TypeError("evidence_refs must contain EvidenceRef values")
        for previous, following in zip(edges, edges[1:]):
            if previous.to_node != following.from_node:
                raise ValueError("path_edges must form a continuous directed path")
        if edges and edges[-1].to_node != self.node.node_id:
            raise ValueError("the final path edge must terminate at the retrieved node")
        evidence_by_source = {item.source_ref: item for item in evidence}
        for edge in edges:
            evidence_item = evidence_by_source.get(edge.source_ref)
            if evidence_item is None or evidence_item.evidence_grade != edge.evidence_grade:
                raise ValueError("every path edge must have matching source evidence and grade")
        object.__setattr__(self, "path_edges", edges)
        object.__setattr__(self, "evidence_refs", evidence)

    @property
    def evidence_backed(self) -> bool:
        return bool(self.evidence_refs)


@dataclass(frozen=True, slots=True)
class ContextRetrievalResult:
    request: ContextRetrievalRequest
    facts: tuple[ContextFact, ...]
    snapshot_version: str
    completed_at: datetime
    complete: bool = True
    incomplete_reason: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.request, ContextRetrievalRequest):
            raise TypeError("request must be ContextRetrievalRequest")
        facts = tuple(self.facts)
        if any(not isinstance(item, ContextFact) for item in facts):
            raise TypeError("facts must contain ContextFact values")
        if len({item.node.node_id for item in facts}) != len(facts):
            raise ValueError("retrieval result cannot contain duplicate graph nodes")
        allowed = set(self.request.scopes)
        for fact in facts:
            if fact.node.scope not in allowed or any(edge.scope not in allowed for edge in fact.path_edges):
                raise ValueError("retrieval result contains data outside authorized scopes")
        object.__setattr__(self, "facts", facts)
        if not isinstance(self.snapshot_version, str) or not self.snapshot_version.strip():
            raise ValueError("snapshot_version must be non-empty")
        if not isinstance(self.complete, bool):
            raise TypeError("complete must be bool")
        if self.complete and self.incomplete_reason is not None:
            raise ValueError("complete result cannot carry an incomplete_reason")
        if not self.complete and (not isinstance(self.incomplete_reason, str) or not self.incomplete_reason.strip()):
            raise ValueError("incomplete result requires an incomplete_reason")
        if self.completed_at.tzinfo is None or self.completed_at.utcoffset() is None:
            raise ValueError("completed_at must be timezone-aware")
        object.__setattr__(self, "completed_at", self.completed_at.astimezone(timezone.utc))


@dataclass(frozen=True, slots=True)
class ContextAssembly:
    assembly_id: ContextAssemblyId
    query_id: ContextQueryId
    scopes: tuple[ScopeRef, ...]
    facts: tuple[ContextFact, ...]
    snapshot_version: str
    assembled_at: datetime
    complete: bool
    incomplete_reason: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.assembly_id, ContextAssemblyId) or not isinstance(self.query_id, ContextQueryId):
            raise TypeError("assembly_id and query_id require their dedicated identifier types")
        scopes = tuple(self.scopes)
        facts = tuple(self.facts)
        if not scopes or any(not isinstance(item, ScopeRef) for item in scopes):
            raise ValueError("assembly requires explicit authorized scopes")
        if any(not isinstance(item, ContextFact) for item in facts):
            raise TypeError("facts must contain ContextFact values")
        allowed = set(scopes)
        if any(fact.node.scope not in allowed or any(edge.scope not in allowed for edge in fact.path_edges) for fact in facts):
            raise ValueError("assembly contains data outside authorized scopes")
        object.__setattr__(self, "scopes", scopes)
        object.__setattr__(self, "facts", facts)
        if not isinstance(self.snapshot_version, str) or not self.snapshot_version.strip():
            raise ValueError("snapshot_version must be non-empty")
        if self.assembled_at.tzinfo is None or self.assembled_at.utcoffset() is None:
            raise ValueError("assembled_at must be timezone-aware")
        object.__setattr__(self, "assembled_at", self.assembled_at.astimezone(timezone.utc))
        if not isinstance(self.complete, bool):
            raise TypeError("complete must be bool")
        if self.complete and self.incomplete_reason is not None:
            raise ValueError("complete assembly cannot carry an incomplete_reason")
        if not self.complete and (not isinstance(self.incomplete_reason, str) or not self.incomplete_reason.strip()):
            raise ValueError("incomplete assembly requires an incomplete_reason")

    @classmethod
    def from_result(cls, result: ContextRetrievalResult, *, assembly_id: ContextAssemblyId | None = None) -> ContextAssembly:
        if not isinstance(result, ContextRetrievalResult):
            raise TypeError("result must be ContextRetrievalResult")
        return cls(
            assembly_id=assembly_id or ContextAssemblyId.new(),
            query_id=result.request.query_id,
            scopes=result.request.scopes,
            facts=result.facts,
            snapshot_version=result.snapshot_version,
            assembled_at=datetime.now(timezone.utc),
            complete=result.complete,
            incomplete_reason=result.incomplete_reason,
        )
