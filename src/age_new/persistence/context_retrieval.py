"""Bounded, scope-safe directed graph traversal for context retrieval."""
from __future__ import annotations

from collections import deque
from datetime import datetime, timezone
from hashlib import sha256
import sqlite3
import time
from typing import Callable

from age_new.domain.contexts import (
    ContextFact, ContextRetrievalRequest, ContextRetrievalResult,
)
from age_new.domain.evidence import EvidenceGrade, EvidenceRef
from age_new.domain.graph import GraphLifecycleState, ScopeRef
from age_new.domain.ids import EvidenceId, GraphNodeId

from .graph_repository import GraphRepository


class ContextRetrievalEngine:
    """Retrieves active graph facts from explicit roots without crossing scope boundaries."""

    MAX_EDGES_PER_NODE = 1_000

    def __init__(
        self,
        repository: GraphRepository | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.repository = repository or GraphRepository()
        self.clock = clock

    @staticmethod
    def _valid_at(valid_from, valid_until, as_of: datetime) -> bool:
        return (valid_from is None or valid_from <= as_of) and (
            valid_until is None or as_of <= valid_until
        )

    @staticmethod
    def _evidence_for_path(edges) -> tuple[EvidenceRef, ...]:
        evidence = {}
        for edge in edges:
            digest = sha256(
                f"{edge.edge_id.value}\0{edge.source_ref}".encode("utf-8")
            ).hexdigest()[:32]
            reference = EvidenceRef(
                evidence_id=EvidenceId(f"edge:{digest}"),
                source_ref=edge.source_ref,
                evidence_grade=edge.evidence_grade,
                observed_at=edge.observed_at,
                valid_from=edge.valid_from,
                valid_until=edge.valid_until,
            )
            evidence[reference.evidence_id] = reference
        return tuple(evidence[key] for key in sorted(evidence, key=lambda item: item.value))

    @staticmethod
    def _snapshot_version(connection: sqlite3.Connection) -> str:
        generation_id = connection.execute(
            "SELECT generation_id FROM graph_projection_active WHERE singleton = 1"
        ).fetchone()["generation_id"]
        nodes = connection.execute(
            "SELECT COUNT(*) AS count FROM graph_generation_nodes WHERE generation_id = ?",
            (generation_id,),
        ).fetchone()
        edges = connection.execute(
            "SELECT COUNT(*) AS count FROM graph_generation_edges WHERE generation_id = ?",
            (generation_id,),
        ).fetchone()
        return f"graph:{generation_id}:n{nodes['count']}:e{edges['count']}"

    def retrieve(
        self, connection: sqlite3.Connection, request: ContextRetrievalRequest
    ) -> ContextRetrievalResult:
        if not isinstance(request, ContextRetrievalRequest):
            raise TypeError("request must be ContextRetrievalRequest")
        if not connection.in_transaction:
            raise RuntimeError("context retrieval requires a consistent unit-of-work transaction")

        started = self.clock()
        as_of = request.as_of or datetime.now(timezone.utc)
        snapshot = self._snapshot_version(connection)
        if request.query_text is not None:
            return ContextRetrievalResult(
                request=request, facts=(), snapshot_version=snapshot,
                completed_at=datetime.now(timezone.utc), complete=False,
                incomplete_reason="text_search_backend_not_configured",
            )

        allowed_scopes = set(request.scopes)
        queue = deque()
        visited: set[GraphNodeId] = set()
        facts: list[ContextFact] = []
        incomplete_reason = None

        for root_id in request.root_node_ids:
            if self.clock() - started >= request.time_budget_ms / 1_000:
                incomplete_reason = "time_budget_exceeded"
                break
            node = self.repository.get_node(connection, root_id)
            if node is None or node.scope not in allowed_scopes:
                continue
            if node.lifecycle_state is not GraphLifecycleState.ACTIVE:
                continue
            if not self._valid_at(node.valid_from, node.valid_until, as_of):
                continue
            if node.node_id in visited:
                continue
            if not request.node_types or node.node_type in request.node_types:
                if len(facts) >= request.max_results:
                    incomplete_reason = "max_results_reached"
                    break
                facts.append(ContextFact(node=node))
            visited.add(node.node_id)
            queue.append((node, 0, ()))

        while queue and incomplete_reason is None:
            if self.clock() - started >= request.time_budget_ms / 1_000:
                incomplete_reason = "time_budget_exceeded"
                break
            current, depth, path_edges = queue.popleft()
            edges = self.repository.list_edges_for_node(
                connection, current.node_id, direction="outbound",
                limit=self.MAX_EDGES_PER_NODE,
            )
            if len(edges) >= self.MAX_EDGES_PER_NODE:
                incomplete_reason = "edge_fanout_limit_reached"
                break
            eligible_edges = [
                edge for edge in edges
                if edge.scope in allowed_scopes
                and edge.lifecycle_state is GraphLifecycleState.ACTIVE
                and (not request.edge_types or edge.edge_type in request.edge_types)
                and self._valid_at(edge.valid_from, edge.valid_until, as_of)
            ]
            if depth >= request.max_depth:
                for edge in eligible_edges:
                    if edge.to_node in visited:
                        continue
                    target = self.repository.get_node(connection, edge.to_node)
                    if (
                        target is not None
                        and target.scope in allowed_scopes
                        and target.scope == edge.scope
                        and target.lifecycle_state is GraphLifecycleState.ACTIVE
                        and self._valid_at(target.valid_from, target.valid_until, as_of)
                    ):
                        incomplete_reason = "max_depth_reached"
                        break
                continue

            for edge in eligible_edges:
                if self.clock() - started >= request.time_budget_ms / 1_000:
                    incomplete_reason = "time_budget_exceeded"
                    break
                target = self.repository.get_node(connection, edge.to_node)
                if target is None or target.scope not in allowed_scopes:
                    continue
                if target.scope != edge.scope:
                    continue
                if target.lifecycle_state is not GraphLifecycleState.ACTIVE:
                    continue
                if not self._valid_at(target.valid_from, target.valid_until, as_of):
                    continue
                if target.node_id in visited:
                    continue
                include_fact = not request.node_types or target.node_type in request.node_types
                if include_fact and len(facts) >= request.max_results:
                    incomplete_reason = "max_results_reached"
                    break
                visited.add(target.node_id)
                next_path = (*path_edges, edge)
                queue.append((target, depth + 1, next_path))
                if include_fact:
                    facts.append(ContextFact(
                        node=target,
                        path_edges=next_path,
                        evidence_refs=self._evidence_for_path(next_path),
                    ))
            if incomplete_reason is not None:
                break

        return ContextRetrievalResult(
            request=request,
            facts=tuple(facts),
            snapshot_version=snapshot,
            completed_at=datetime.now(timezone.utc),
            complete=incomplete_reason is None,
            incomplete_reason=incomplete_reason,
        )
