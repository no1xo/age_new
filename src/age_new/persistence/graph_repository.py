"""Transactional, append-only repository for versioned Context Graph generations."""
from __future__ import annotations

from datetime import datetime
import sqlite3

from age_new.domain.evidence import EvidenceGrade
from age_new.domain.graph import (
    GraphEdge, GraphEdgeType, GraphLifecycleState, GraphNode, GraphNodeType,
    ScopeRef, ScopeType,
)
from age_new.domain.ids import AgentId, GraphEdgeId, GraphNodeId, TaskId, WorkspaceId


class GraphRecordConflict(RuntimeError):
    """A graph identifier was reused for a different immutable record."""


def _require_transaction(connection: sqlite3.Connection) -> None:
    if not connection.in_transaction:
        raise RuntimeError("graph writes require an active unit-of-work transaction")


def _scope_values(scope: ScopeRef) -> tuple[str, str | None]:
    return scope.scope_type.value, str(scope.scope_id) if scope.scope_id is not None else None


def _scope_from_row(row: sqlite3.Row) -> ScopeRef:
    scope_type = ScopeType(row["scope_type"])
    scope_id = row["scope_id"]
    if scope_type is ScopeType.AGENT_LOCAL:
        typed_id = AgentId(scope_id)
    elif scope_type is ScopeType.TASK:
        typed_id = TaskId(scope_id)
    elif scope_type is ScopeType.WORKSPACE:
        typed_id = WorkspaceId(scope_id)
    else:
        typed_id = None
    return ScopeRef(scope_type, typed_id)


def _optional_datetime(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value is not None else None


class GraphRepository:
    """Reads only the active generation; writes target active or explicit building generations."""

    @staticmethod
    def active_generation_id(connection: sqlite3.Connection) -> str:
        row = connection.execute(
            "SELECT generation_id FROM graph_projection_active WHERE singleton = 1"
        ).fetchone()
        if row is None:
            raise RuntimeError("Context Graph has no active projection generation")
        return row["generation_id"]

    @classmethod
    def _generation(
        cls, connection: sqlite3.Connection, generation_id: str | None, *, write: bool = False,
    ) -> str:
        selected = generation_id or cls.active_generation_id(connection)
        row = connection.execute(
            "SELECT state FROM graph_projection_generations WHERE generation_id = ?",
            (selected,),
        ).fetchone()
        if row is None:
            raise KeyError("projection generation does not exist")
        allowed = {"active", "building"} if write else ({"active", "building", "retired"} if generation_id is not None else {"active"})
        if row["state"] not in allowed:
            raise ValueError("projection generation is not available for this operation")
        return selected

    def add_node(
        self, connection: sqlite3.Connection, node: GraphNode, *,
        generation_id: str | None = None,
    ) -> bool:
        if not isinstance(node, GraphNode):
            raise TypeError("node must be GraphNode")
        _require_transaction(connection)
        generation = self._generation(connection, generation_id, write=True)
        existing = self.get_node(connection, node.node_id, generation_id=generation)
        if existing is not None:
            if existing == node:
                return False
            raise GraphRecordConflict("node_id already identifies a different immutable record in this generation")
        scope_type, scope_id = _scope_values(node.scope)
        connection.execute(
            """INSERT INTO graph_generation_nodes (
                generation_id, node_id, node_type, schema_version, canonical_ref,
                scope_type, scope_id, created_at, observed_at, valid_from,
                valid_until, lifecycle_state
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                generation, str(node.node_id), node.node_type.value, node.schema_version,
                node.canonical_ref, scope_type, scope_id, node.created_at.isoformat(),
                node.observed_at.isoformat(),
                node.valid_from.isoformat() if node.valid_from else None,
                node.valid_until.isoformat() if node.valid_until else None,
                node.lifecycle_state.value,
            ),
        )
        return True

    def add_edge(
        self, connection: sqlite3.Connection, edge: GraphEdge, *,
        generation_id: str | None = None,
    ) -> bool:
        if not isinstance(edge, GraphEdge):
            raise TypeError("edge must be GraphEdge")
        _require_transaction(connection)
        generation = self._generation(connection, generation_id, write=True)
        existing = self.get_edge(connection, edge.edge_id, generation_id=generation)
        if existing is not None:
            if existing == edge:
                return False
            raise GraphRecordConflict("edge_id already identifies a different immutable record in this generation")
        source = self.get_node(connection, edge.from_node, generation_id=generation)
        target = self.get_node(connection, edge.to_node, generation_id=generation)
        if source is None or target is None:
            raise ValueError("both graph edge endpoints must exist in the same generation before the edge is appended")
        if source.scope != edge.scope or target.scope != edge.scope:
            raise ValueError("graph edge and both endpoint nodes must have the same scope")
        if edge.supersedes_edge_id is not None:
            previous = self.get_edge(connection, edge.supersedes_edge_id, generation_id=generation)
            if previous is None:
                raise ValueError("superseded graph edge must already exist in the same generation")
            if previous.scope != edge.scope:
                raise ValueError("superseded graph edge must have the same scope")
        scope_type, scope_id = _scope_values(edge.scope)
        connection.execute(
            """INSERT INTO graph_generation_edges (
                generation_id, edge_id, edge_type, from_node, to_node, scope_type,
                scope_id, schema_version, observed_at, source_ref, evidence_grade,
                valid_from, valid_until, supersedes_edge_id, lifecycle_state
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                generation, str(edge.edge_id), edge.edge_type.value, str(edge.from_node),
                str(edge.to_node), scope_type, scope_id, edge.schema_version,
                edge.observed_at.isoformat(), edge.source_ref, edge.evidence_grade.value,
                edge.valid_from.isoformat() if edge.valid_from else None,
                edge.valid_until.isoformat() if edge.valid_until else None,
                str(edge.supersedes_edge_id) if edge.supersedes_edge_id else None,
                edge.lifecycle_state.value,
            ),
        )
        return True

    def get_node(
        self, connection: sqlite3.Connection, node_id: GraphNodeId, *,
        generation_id: str | None = None,
    ) -> GraphNode | None:
        if not isinstance(node_id, GraphNodeId):
            raise TypeError("node_id must be GraphNodeId")
        generation = self._generation(connection, generation_id)
        row = connection.execute(
            "SELECT * FROM graph_generation_nodes WHERE generation_id = ? AND node_id = ?",
            (generation, str(node_id)),
        ).fetchone()
        return self._node_from_row(row) if row is not None else None

    def get_edge(
        self, connection: sqlite3.Connection, edge_id: GraphEdgeId, *,
        generation_id: str | None = None,
    ) -> GraphEdge | None:
        if not isinstance(edge_id, GraphEdgeId):
            raise TypeError("edge_id must be GraphEdgeId")
        generation = self._generation(connection, generation_id)
        row = connection.execute(
            "SELECT * FROM graph_generation_edges WHERE generation_id = ? AND edge_id = ?",
            (generation, str(edge_id)),
        ).fetchone()
        return self._edge_from_row(row) if row is not None else None

    def list_nodes(
        self, connection: sqlite3.Connection, scope: ScopeRef, *,
        include_tombstoned: bool = True, limit: int = 100,
        after_node_id: GraphNodeId | None = None,
    ) -> tuple[GraphNode, ...]:
        if not isinstance(scope, ScopeRef):
            raise TypeError("scope must be ScopeRef")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1_000:
            raise ValueError("limit must be between 1 and 1000")
        if not isinstance(include_tombstoned, bool):
            raise TypeError("include_tombstoned must be bool")
        if after_node_id is not None and not isinstance(after_node_id, GraphNodeId):
            raise TypeError("after_node_id must be GraphNodeId")
        generation = self.active_generation_id(connection)
        scope_type, scope_id = _scope_values(scope)
        sql = "SELECT * FROM graph_generation_nodes WHERE generation_id = ? AND scope_type = ? AND scope_id IS ?"
        parameters: list[object] = [generation, scope_type, scope_id]
        if not include_tombstoned:
            sql += " AND lifecycle_state <> ?"
            parameters.append(GraphLifecycleState.TOMBSTONED.value)
        if after_node_id is not None:
            sql += " AND node_id > ?"
            parameters.append(str(after_node_id))
        sql += " ORDER BY node_id ASC LIMIT ?"
        parameters.append(limit)
        return tuple(self._node_from_row(row) for row in connection.execute(sql, parameters).fetchall())

    def list_edges_for_node(
        self, connection: sqlite3.Connection, node_id: GraphNodeId, *,
        direction: str = "both", limit: int = 100,
    ) -> tuple[GraphEdge, ...]:
        if not isinstance(node_id, GraphNodeId):
            raise TypeError("node_id must be GraphNodeId")
        if direction not in {"inbound", "outbound", "both"}:
            raise ValueError("direction must be inbound, outbound, or both")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1_000:
            raise ValueError("limit must be between 1 and 1000")
        generation = self.active_generation_id(connection)
        if direction == "inbound":
            predicate, parameters = "to_node = ?", [str(node_id)]
        elif direction == "outbound":
            predicate, parameters = "from_node = ?", [str(node_id)]
        else:
            predicate, parameters = "(from_node = ? OR to_node = ?)", [str(node_id), str(node_id)]
        rows = connection.execute(
            f"SELECT * FROM graph_generation_edges WHERE generation_id = ? AND {predicate} ORDER BY edge_id ASC LIMIT ?",
            (generation, *parameters, limit),
        ).fetchall()
        return tuple(self._edge_from_row(row) for row in rows)

    @staticmethod
    def _node_from_row(row: sqlite3.Row) -> GraphNode:
        return GraphNode(
            node_id=GraphNodeId(row["node_id"]), node_type=GraphNodeType(row["node_type"]),
            schema_version=row["schema_version"], canonical_ref=row["canonical_ref"],
            scope=_scope_from_row(row), created_at=datetime.fromisoformat(row["created_at"]),
            observed_at=datetime.fromisoformat(row["observed_at"]),
            valid_from=_optional_datetime(row["valid_from"]),
            valid_until=_optional_datetime(row["valid_until"]),
            lifecycle_state=GraphLifecycleState(row["lifecycle_state"]),
        )

    @staticmethod
    def _edge_from_row(row: sqlite3.Row) -> GraphEdge:
        return GraphEdge(
            edge_id=GraphEdgeId(row["edge_id"]), edge_type=GraphEdgeType(row["edge_type"]),
            from_node=GraphNodeId(row["from_node"]), to_node=GraphNodeId(row["to_node"]),
            scope=_scope_from_row(row), schema_version=row["schema_version"],
            observed_at=datetime.fromisoformat(row["observed_at"]), source_ref=row["source_ref"],
            evidence_grade=EvidenceGrade(row["evidence_grade"]),
            valid_from=_optional_datetime(row["valid_from"]),
            valid_until=_optional_datetime(row["valid_until"]),
            supersedes_edge_id=GraphEdgeId(row["supersedes_edge_id"]) if row["supersedes_edge_id"] else None,
            lifecycle_state=GraphLifecycleState(row["lifecycle_state"]),
        )
