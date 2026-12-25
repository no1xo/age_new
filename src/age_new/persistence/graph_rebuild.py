"""Crash-safe Context Graph generation rebuild and atomic activation."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
import sqlite3
from uuid import uuid4

from age_new.domain.events import DomainEvent
from age_new.domain.ids import EventId

from .graph_projector import GraphProjectionBatch


class ProjectionGenerationError(RuntimeError):
    """A projection generation could not be safely built or activated."""


class ProjectionGenerationIncomplete(ProjectionGenerationError):
    """At least one canonical event has no receipt in the candidate generation."""


@dataclass(frozen=True, slots=True)
class GraphProjectionGeneration:
    generation_id: str
    state: str
    projection_name: str
    projection_version: int
    source_event_count: int
    source_high_watermark: int
    content_hash: str | None
    activated_at: datetime | None


ProjectionBuilder = Callable[[DomainEvent], GraphProjectionBatch]


class GraphProjectionRebuilder:
    """Rebuilds into an isolated generation; active reads switch in one transaction.

    The builder is deliberately supplied by the caller. This layer does not infer
    domain-event semantics or invent graph nodes/edges from arbitrary payloads.
    Every event must yield one batch; an empty batch is an explicit no-op receipt.
    """

    def __init__(self, database) -> None:
        self.database = database

    @staticmethod
    def _validate_contract(
        projection_name: str, projection_version: int, page_size: int,
    ) -> None:
        if not isinstance(projection_name, str) or not projection_name.strip():
            raise ValueError("projection_name must be non-empty")
        if (
            isinstance(projection_version, bool)
            or not isinstance(projection_version, int)
            or projection_version < 1
        ):
            raise ValueError("projection_version must be a positive integer")
        if isinstance(page_size, bool) or not isinstance(page_size, int) or not 1 <= page_size <= 1_000:
            raise ValueError("page_size must be between 1 and 1000")

    def _prepare_generation(
        self, *, projection_name: str, projection_version: int,
        generation_id: str | None,
    ) -> str:
        with self.database.transaction() as uow:
            connection = uow.connection
            if generation_id is None:
                existing = connection.execute(
                    "SELECT generation_id, projection_version FROM graph_projection_generations "
                    "WHERE projection_name = ? AND state = 'building'",
                    (projection_name,),
                ).fetchone()
                if existing is not None:
                    if existing["projection_version"] != projection_version:
                        raise ProjectionGenerationError(
                            "an unfinished generation exists with a different projection version"
                        )
                    return existing["generation_id"]
                generation_id = f"graph-{uuid4().hex}"
            if not isinstance(generation_id, str) or not generation_id.strip():
                raise ValueError("generation_id must be non-empty")
            existing = connection.execute(
                "SELECT state, projection_name, projection_version "
                "FROM graph_projection_generations WHERE generation_id = ?",
                (generation_id,),
            ).fetchone()
            if existing is not None:
                if (
                    existing["state"] != "building"
                    or existing["projection_name"] != projection_name
                    or existing["projection_version"] != projection_version
                ):
                    raise ProjectionGenerationError(
                        "generation_id does not identify a matching building generation"
                    )
                return generation_id
            event_state = connection.execute(
                "SELECT COUNT(*) AS count, COALESCE(MAX(rowid), 0) AS watermark FROM events"
            ).fetchone()
            connection.execute(
                """INSERT INTO graph_projection_generations (
                    generation_id, state, projection_name, projection_version,
                    started_at, source_event_count, source_high_watermark
                ) VALUES (?, 'building', ?, ?, ?, ?, ?)""",
                (
                    generation_id, projection_name, projection_version,
                    datetime.now(timezone.utc).isoformat(),
                    event_state["count"], event_state["watermark"],
                ),
            )
            return generation_id

    def _project_missing(
        self, generation_id: str, *, projection_name: str,
        projection_version: int, builder: ProjectionBuilder, page_size: int,
    ) -> None:
        from .event_store import EventStore

        while True:
            with self.database.transaction() as uow:
                rows = uow.connection.execute(
                    """SELECT e.* FROM events e
                       LEFT JOIN graph_generation_receipts r
                         ON r.generation_id = ?
                        AND r.event_id = e.event_id
                        AND r.projection_name = ?
                        AND r.projection_version = ?
                       WHERE r.event_id IS NULL
                       ORDER BY e.rowid ASC
                       LIMIT ?""",
                    (generation_id, projection_name, projection_version, page_size),
                ).fetchall()
                if not rows:
                    return
                for row in rows:
                    event = EventStore._from_row(row)
                    batch = builder(event)
                    if not isinstance(batch, GraphProjectionBatch):
                        raise TypeError("projection builder must return GraphProjectionBatch")
                    if (
                        batch.event_id != event.event_id
                        or batch.projection_name != projection_name
                        or batch.projection_version != projection_version
                    ):
                        raise ProjectionGenerationError(
                            "projection builder returned a batch outside the rebuild contract"
                        )
                    uow.graph_projector.apply(
                        uow.connection, batch, generation_id=generation_id,
                    )

    def _activate(
        self, generation_id: str, *, projection_name: str,
        projection_version: int,
    ) -> GraphProjectionGeneration:
        with self.database.transaction() as uow:
            connection = uow.connection
            generation = connection.execute(
                "SELECT * FROM graph_projection_generations WHERE generation_id = ?",
                (generation_id,),
            ).fetchone()
            if (
                generation is None or generation["state"] != "building"
                or generation["projection_name"] != projection_name
                or generation["projection_version"] != projection_version
            ):
                raise ProjectionGenerationError("candidate generation is no longer buildable")

            event_state = connection.execute(
                "SELECT COUNT(*) AS count, COALESCE(MAX(rowid), 0) AS watermark FROM events"
            ).fetchone()
            receipt_state = connection.execute(
                """SELECT COUNT(*) AS count FROM graph_generation_receipts
                   WHERE generation_id = ? AND projection_name = ?
                     AND projection_version = ?""",
                (generation_id, projection_name, projection_version),
            ).fetchone()
            if receipt_state["count"] != event_state["count"]:
                raise ProjectionGenerationIncomplete(
                    "candidate generation is missing one or more canonical event receipts"
                )
            receipts = connection.execute(
                """SELECT event_id, content_hash FROM graph_generation_receipts
                   WHERE generation_id = ? AND projection_name = ?
                     AND projection_version = ? ORDER BY event_id ASC""",
                (generation_id, projection_name, projection_version),
            ).fetchall()
            material = "\n".join(
                f"{row['event_id']}:{row['content_hash']}" for row in receipts
            ).encode("utf-8")
            content_hash = sha256(material).hexdigest()
            old_active = connection.execute(
                "SELECT generation_id FROM graph_projection_active WHERE singleton = 1"
            ).fetchone()
            if old_active is None:
                raise ProjectionGenerationError("active projection pointer is missing")
            activated_at = datetime.now(timezone.utc).isoformat()
            connection.execute(
                "UPDATE graph_projection_generations SET state = 'retired' WHERE generation_id = ?",
                (old_active["generation_id"],),
            )
            connection.execute(
                """UPDATE graph_projection_generations
                   SET state = 'active', activated_at = ?, source_event_count = ?,
                       source_high_watermark = ?, content_hash = ?
                   WHERE generation_id = ?""",
                (
                    activated_at, event_state["count"], event_state["watermark"],
                    content_hash, generation_id,
                ),
            )
            connection.execute(
                "UPDATE graph_projection_active SET generation_id = ? WHERE singleton = 1",
                (generation_id,),
            )
            return GraphProjectionGeneration(
                generation_id=generation_id, state="active",
                projection_name=projection_name,
                projection_version=projection_version,
                source_event_count=event_state["count"],
                source_high_watermark=event_state["watermark"],
                content_hash=content_hash,
                activated_at=datetime.fromisoformat(activated_at),
            )

    def rebuild(
        self, builder: ProjectionBuilder, *,
        projection_name: str = "context-graph",
        projection_version: int = 1,
        generation_id: str | None = None,
        page_size: int = 100,
    ) -> GraphProjectionGeneration:
        if not callable(builder):
            raise TypeError("builder must be callable")
        self._validate_contract(projection_name, projection_version, page_size)
        candidate = self._prepare_generation(
            projection_name=projection_name,
            projection_version=projection_version,
            generation_id=generation_id,
        )
        self._project_missing(
            candidate, projection_name=projection_name,
            projection_version=projection_version,
            builder=builder, page_size=page_size,
        )
        return self._activate(
            candidate, projection_name=projection_name,
            projection_version=projection_version,
        )
