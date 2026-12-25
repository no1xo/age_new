"""Idempotent, transactional application of explicit event-to-graph projections."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from hashlib import sha256
import json
import re
import sqlite3

from age_new.domain.graph import GraphEdge, GraphNode
from age_new.domain.ids import EventId, OpaqueId

from .graph_repository import GraphRepository


class GraphProjectionConflict(RuntimeError):
    """A projection key was replayed with content different from its first commit."""


def _id_value(value: OpaqueId | None) -> str | None:
    return str(value) if value is not None else None


def _scope_value(scope) -> dict[str, str | None]:
    return {"type": scope.scope_type.value, "id": _id_value(scope.scope_id)}


def _node_value(node: GraphNode) -> dict[str, object]:
    return {
        "node_id": str(node.node_id), "node_type": node.node_type.value,
        "schema_version": node.schema_version, "canonical_ref": node.canonical_ref,
        "scope": _scope_value(node.scope), "created_at": node.created_at.isoformat(),
        "observed_at": node.observed_at.isoformat(),
        "valid_from": node.valid_from.isoformat() if node.valid_from else None,
        "valid_until": node.valid_until.isoformat() if node.valid_until else None,
        "lifecycle_state": node.lifecycle_state.value,
    }


def _edge_value(edge: GraphEdge) -> dict[str, object]:
    return {
        "edge_id": str(edge.edge_id), "edge_type": edge.edge_type.value,
        "from_node": str(edge.from_node), "to_node": str(edge.to_node),
        "scope": _scope_value(edge.scope), "schema_version": edge.schema_version,
        "observed_at": edge.observed_at.isoformat(), "source_ref": edge.source_ref,
        "evidence_grade": edge.evidence_grade.value,
        "valid_from": edge.valid_from.isoformat() if edge.valid_from else None,
        "valid_until": edge.valid_until.isoformat() if edge.valid_until else None,
        "supersedes_edge_id": _id_value(edge.supersedes_edge_id),
        "lifecycle_state": edge.lifecycle_state.value,
    }


@dataclass(frozen=True, slots=True)
class GraphProjectionBatch:
    event_id: EventId
    projection_name: str
    projection_version: int
    nodes: tuple[GraphNode, ...] = ()
    edges: tuple[GraphEdge, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.event_id, EventId):
            raise TypeError("event_id must be EventId")
        if not isinstance(self.projection_name, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", self.projection_name):
            raise ValueError("projection_name must contain 1-128 safe characters")
        if isinstance(self.projection_version, bool) or not isinstance(self.projection_version, int) or self.projection_version < 1:
            raise ValueError("projection_version must be a positive integer")
        nodes = tuple(self.nodes)
        edges = tuple(self.edges)
        if any(not isinstance(item, GraphNode) for item in nodes):
            raise TypeError("nodes must contain GraphNode values")
        if any(not isinstance(item, GraphEdge) for item in edges):
            raise TypeError("edges must contain GraphEdge values")
        if len({item.node_id for item in nodes}) != len(nodes):
            raise ValueError("projection batch contains duplicate node IDs")
        if len({item.edge_id for item in edges}) != len(edges):
            raise ValueError("projection batch contains duplicate edge IDs")
        object.__setattr__(self, "nodes", nodes)
        object.__setattr__(self, "edges", edges)

    @property
    def content_hash(self) -> str:
        material = {
            "event_id": str(self.event_id),
            "projection_name": self.projection_name,
            "projection_version": self.projection_version,
            "nodes": [_node_value(item) for item in self.nodes],
            "edges": [_edge_value(item) for item in self.edges],
        }
        canonical = json.dumps(material, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return sha256(canonical.encode("utf-8")).hexdigest()


class GraphProjector:
    """Applies caller-defined projection batches; it never guesses event semantics."""

    def __init__(self, repository: GraphRepository | None = None) -> None:
        self.repository = repository or GraphRepository()

    def apply(
        self, connection: sqlite3.Connection, batch: GraphProjectionBatch, *,
        generation_id: str | None = None,
    ) -> bool:
        """Apply to active and building generations, or one explicit replay target.

        Empty batches are durable no-op receipts for events with no graph effect.
        """
        if not isinstance(batch, GraphProjectionBatch):
            raise TypeError("batch must be GraphProjectionBatch")
        if not connection.in_transaction:
            raise RuntimeError("graph projections require an active unit-of-work transaction")
        source = connection.execute(
            "SELECT 1 FROM events WHERE event_id = ?", (str(batch.event_id),)
        ).fetchone()
        if source is None:
            raise ValueError("projection source event must be committed in the same database")

        if generation_id is None:
            active = GraphRepository.active_generation_id(connection)
            targets = [active]
            targets.extend(
                row["generation_id"] for row in connection.execute(
                    "SELECT generation_id FROM graph_projection_generations "
                    "WHERE state = 'building' ORDER BY generation_id"
                ).fetchall()
                if row["generation_id"] != active
            )
        else:
            targets = [generation_id]

        changed = False
        for target in targets:
            generation = connection.execute(
                "SELECT state, projection_name, projection_version "
                "FROM graph_projection_generations WHERE generation_id = ?",
                (target,),
            ).fetchone()
            if generation is None or generation["state"] not in {"active", "building"}:
                raise ValueError("target projection generation is missing or not writable")
            if generation["state"] == "building" and generation["projection_version"] != batch.projection_version:
                if generation_id is None:
                    continue
                raise ValueError("batch version does not match the explicit building generation")
            if generation["projection_name"] != batch.projection_name:
                raise ValueError("projection batch name does not match target generation contract")

            existing = connection.execute(
                """SELECT content_hash FROM graph_generation_receipts
                   WHERE generation_id = ? AND event_id = ?
                     AND projection_name = ? AND projection_version = ?""",
                (target, str(batch.event_id), batch.projection_name, batch.projection_version),
            ).fetchone()
            if existing is not None:
                if existing["content_hash"] != batch.content_hash:
                    raise GraphProjectionConflict(
                        "projection key already committed with different content"
                    )
                continue

            for node in batch.nodes:
                self.repository.add_node(connection, node, generation_id=target)
            for edge in batch.edges:
                self.repository.add_edge(connection, edge, generation_id=target)
            projected_at = datetime.now(timezone.utc).isoformat()
            connection.execute(
                """INSERT INTO graph_generation_receipts
                   (generation_id, event_id, projection_name, projection_version,
                    content_hash, projected_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (
                    target, str(batch.event_id), batch.projection_name,
                    batch.projection_version, batch.content_hash, projected_at,
                ),
            )
            if target == "legacy-v1":
                connection.execute(
                    """INSERT INTO graph_projection_receipts
                       (event_id, projection_name, projection_version, content_hash, projected_at)
                       VALUES (?, ?, ?, ?, ?)""",
                    (
                        str(batch.event_id), batch.projection_name,
                        batch.projection_version, batch.content_hash, projected_at,
                    ),
                )
            changed = True
        return changed
