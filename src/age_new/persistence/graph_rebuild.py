"""Crash-safe Context Graph generation rebuild and atomic activation."""
from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
import time
from uuid import uuid4

from age_new.domain.events import DomainEvent
from age_new.telemetry import (
    TelemetryEvent, TelemetryKind, TelemetrySink, record_telemetry, utc_now,
)

from .graph_projector import (
    EventGraphProjectionBuilder, GraphProjectionBatch, GraphProjectionConflict,
)


class ProjectionGenerationError(RuntimeError):
    """A projection generation could not be safely built or activated."""


class ProjectionGenerationIncomplete(ProjectionGenerationError):
    """At least one canonical event has no completed replay receipt."""


@dataclass(frozen=True, slots=True)
class GraphProjectionGeneration:
    generation_id: str
    state: str
    projection_name: str
    builder_version: int
    source_event_count: int
    source_high_watermark: int
    content_hash: str | None
    activated_at: datetime | None


ProjectionBuilder = Callable[[DomainEvent], GraphProjectionBatch | Iterable[GraphProjectionBatch]]


class GraphProjectionRebuilder:
    """Rebuilds an isolated graph generation and atomically switches active reads.

    The caller supplies deterministic domain-specific mappings. The persistence
    layer adds the canonical Event/causality batch for every event, then validates
    and applies all returned batches without inferring payload semantics.
    """

    def __init__(
        self, database, *, telemetry: TelemetrySink | None = None,
        duration_clock=time.monotonic, clock=utc_now,
    ) -> None:
        if not callable(duration_clock):
            raise TypeError("duration_clock must be callable")
        if not callable(clock):
            raise TypeError("clock must be callable")
        self.database = database
        self.telemetry = telemetry
        self.duration_clock = duration_clock
        self.clock = clock

    def _record_rebuild_telemetry(
        self, *, kind: TelemetryKind, started: float | None,
        projection_name: str, result: GraphProjectionGeneration | None = None,
        error: Exception | None = None,
    ) -> None:
        """Best-effort diagnostics must never alter rebuild or activation outcomes."""
        try:
            duration_ms = None
            if started is not None:
                duration_ms = max(0, int((self.duration_clock() - started) * 1000))
            record_telemetry(self.telemetry, TelemetryEvent(
                kind=kind,
                observed_at=self.clock(),
                duration_ms=duration_ms,
                error_code=type(error).__name__ if error is not None else None,
                projection_name=result.projection_name if result is not None else projection_name,
                projection_event_count=result.source_event_count if result is not None else None,
                projection_high_watermark=result.source_high_watermark if result is not None else None,
            ))
        except Exception:
            return

    @staticmethod
    def _validate_contract(
        projection_name: str, builder_version: int, page_size: int,
    ) -> None:
        if projection_name != "context-graph":
            raise ValueError("only the Context Graph projection is rebuildable through this API")
        if isinstance(builder_version, bool) or not isinstance(builder_version, int) or builder_version < 1:
            raise ValueError("builder_version must be a positive integer")
        if isinstance(page_size, bool) or not isinstance(page_size, int) or not 1 <= page_size <= 1_000:
            raise ValueError("page_size must be between 1 and 1000")

    def is_current(self, *, builder_version: int | None = None) -> bool:
        """Return whether the active generation covers the complete Event Store watermark.

        A missing digest or incomplete event-receipt set forces a rebuild, including
        the first startup after the generation migration.
        """
        with self.database.transaction() as uow:
            connection = uow.connection
            generation = connection.execute(
                """SELECT g.source_event_count, g.source_high_watermark, g.content_hash,
                          g.builder_version
                   FROM graph_projection_active AS a
                   JOIN graph_projection_generations AS g
                     ON g.generation_id = a.generation_id
                   WHERE a.singleton = 1 AND g.state = 'active'"""
            ).fetchone()
            if generation is None:
                raise ProjectionGenerationError(
                    "active projection generation is missing or invalid"
                )
            event_state = connection.execute(
                "SELECT COUNT(*) AS count, COALESCE(MAX(rowid), 0) AS watermark FROM events"
            ).fetchone()
            receipt_state = connection.execute(
                """SELECT COUNT(*) AS count FROM graph_generation_event_receipts
                   WHERE generation_id = (
                       SELECT generation_id FROM graph_projection_active WHERE singleton = 1
                   )"""
            ).fetchone()
            return (
                generation["content_hash"] is not None
                and (
                    builder_version is None
                    or generation["builder_version"] == builder_version
                )
                and generation["source_event_count"] == event_state["count"]
                and generation["source_high_watermark"] == event_state["watermark"]
                and receipt_state["count"] == event_state["count"]
            )

    def _prepare_generation(
        self, *, projection_name: str, builder_version: int,
        generation_id: str | None,
    ) -> str:
        with self.database.transaction() as uow:
            connection = uow.connection
            if generation_id is None:
                existing = connection.execute(
                    "SELECT generation_id, builder_version FROM graph_projection_generations "
                    "WHERE projection_name = ? AND state = 'building'",
                    (projection_name,),
                ).fetchone()
                if existing is not None:
                    if existing["builder_version"] != builder_version:
                        raise ProjectionGenerationError(
                            "an unfinished generation exists with a different builder version"
                        )
                    return existing["generation_id"]
                generation_id = f"graph-{uuid4().hex}"
            if not isinstance(generation_id, str) or not generation_id.strip():
                raise ValueError("generation_id must be non-empty")
            existing = connection.execute(
                "SELECT state, projection_name, builder_version "
                "FROM graph_projection_generations WHERE generation_id = ?",
                (generation_id,),
            ).fetchone()
            if existing is not None:
                if (
                    existing["state"] != "building"
                    or existing["projection_name"] != projection_name
                    or existing["builder_version"] != builder_version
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
                    generation_id, state, projection_name, builder_version,
                    started_at, source_event_count, source_high_watermark
                ) VALUES (?, 'building', ?, ?, ?, ?, ?)""",
                (
                    generation_id, projection_name, builder_version,
                    datetime.now(timezone.utc).isoformat(),
                    event_state["count"], event_state["watermark"],
                ),
            )
            return generation_id

    def _project_missing(
        self, generation_id: str, *, builder: ProjectionBuilder, page_size: int,
    ) -> None:
        """Replay the full ordered event stream to reconstruct stateful builders.

        Existing candidate receipts are verified, not blindly skipped. This lets a
        deterministic stateful builder reconstruct its in-memory state after restart.
        """
        from .event_store import EventStore

        last_rowid = 0
        event_graph_builder = EventGraphProjectionBuilder()
        while True:
            with self.database.transaction() as uow:
                rows = uow.connection.execute(
                    """SELECT rowid AS event_rowid, * FROM events
                       WHERE rowid > ? ORDER BY rowid ASC LIMIT ?""",
                    (last_rowid, page_size),
                ).fetchall()
                if not rows:
                    return
                for row in rows:
                    event = EventStore._from_row(row)
                    produced = builder(event)
                    if isinstance(produced, GraphProjectionBatch):
                        batches = (produced,)
                    else:
                        try:
                            batches = tuple(produced)
                        except TypeError as exc:
                            raise TypeError(
                                "projection builder must return a batch or an iterable of batches"
                            ) from exc
                    event_batch = event_graph_builder.build(event)
                    batches = (event_batch, *batches)
                    if any(not isinstance(batch, GraphProjectionBatch) for batch in batches):
                        raise TypeError("projection builder iterable must contain GraphProjectionBatch values")
                    expected = {}
                    for batch in batches:
                        if batch.event_id != event.event_id:
                            raise ProjectionGenerationError(
                                "projection builder returned a batch for a different event"
                            )
                        key = (batch.projection_name, batch.projection_version)
                        if key in expected:
                            raise ProjectionGenerationError(
                                "projection builder returned duplicate projection keys for one event"
                            )
                        expected[key] = batch.content_hash

                    existing = uow.connection.execute(
                        """SELECT projection_name, projection_version, content_hash
                           FROM graph_generation_receipts
                           WHERE generation_id = ? AND event_id = ?""",
                        (generation_id, str(event.event_id)),
                    ).fetchall()
                    existing_hashes = {
                        (receipt["projection_name"], receipt["projection_version"]):
                        receipt["content_hash"] for receipt in existing
                    }
                    if any(expected.get(key) != digest for key, digest in existing_hashes.items()):
                        raise GraphProjectionConflict(
                            "live dual-written projection differs from the rebuild builder"
                        )

                    marker = uow.connection.execute(
                        """SELECT projection_hash FROM graph_generation_event_receipts
                           WHERE generation_id = ? AND event_id = ?""",
                        (generation_id, str(event.event_id)),
                    ).fetchone()
                    projection_material = "\\n".join(
                        f"{name}:{version}:{digest}"
                        for (name, version), digest in sorted(expected.items())
                    ).encode("utf-8")
                    projection_hash = sha256(projection_material).hexdigest()
                    if marker is not None:
                        if marker["projection_hash"] != projection_hash or existing_hashes != expected:
                            raise GraphProjectionConflict(
                                "previously completed event projection no longer matches its builder"
                            )
                    else:
                        for batch in batches:
                            uow.graph_projector.apply(
                                uow.connection, batch, generation_id=generation_id,
                            )
                        uow.connection.execute(
                            """INSERT INTO graph_generation_event_receipts (
                                generation_id, event_id, projection_hash, processed_at
                            ) VALUES (?, ?, ?, ?)""",
                            (
                                generation_id, str(event.event_id), projection_hash,
                                datetime.now(timezone.utc).isoformat(),
                            ),
                        )
                    last_rowid = row["event_rowid"]

    def _activate(
        self, generation_id: str, *, projection_name: str,
        builder_version: int,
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
                or generation["builder_version"] != builder_version
            ):
                raise ProjectionGenerationError("candidate generation is no longer buildable")

            event_state = connection.execute(
                "SELECT COUNT(*) AS count, COALESCE(MAX(rowid), 0) AS watermark FROM events"
            ).fetchone()
            receipt_state = connection.execute(
                "SELECT COUNT(*) AS count FROM graph_generation_event_receipts WHERE generation_id = ?",
                (generation_id,),
            ).fetchone()
            if receipt_state["count"] != event_state["count"]:
                raise ProjectionGenerationIncomplete(
                    "candidate generation is missing one or more canonical event receipts"
                )

            event_receipts = connection.execute(
                """SELECT event_id, projection_hash FROM graph_generation_event_receipts
                   WHERE generation_id = ? ORDER BY event_id ASC""",
                (generation_id,),
            ).fetchall()
            projection_receipts = connection.execute(
                """SELECT event_id, projection_name, projection_version, content_hash
                   FROM graph_generation_receipts WHERE generation_id = ?
                   ORDER BY event_id ASC, projection_name ASC, projection_version ASC""",
                (generation_id,),
            ).fetchall()
            material = "\n".join(
                [f"event:{row['event_id']}:{row['projection_hash']}" for row in event_receipts]
                + [
                    f"projection:{row['event_id']}:{row['projection_name']}:"
                    f"{row['projection_version']}:{row['content_hash']}"
                    for row in projection_receipts
                ]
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
                projection_name=projection_name, builder_version=builder_version,
                source_event_count=event_state["count"],
                source_high_watermark=event_state["watermark"],
                content_hash=content_hash,
                activated_at=datetime.fromisoformat(activated_at),
            )

    def rebuild(
        self, builder: ProjectionBuilder, *,
        projection_name: str = "context-graph",
        builder_version: int = 1,
        generation_id: str | None = None,
        page_size: int = 100,
    ) -> GraphProjectionGeneration:
        if not callable(builder):
            raise TypeError("builder must be callable")
        self._validate_contract(projection_name, builder_version, page_size)
        try:
            started = self.duration_clock()
        except Exception:
            started = None
        try:
            candidate = self._prepare_generation(
                projection_name=projection_name,
                builder_version=builder_version,
                generation_id=generation_id,
            )
            self._project_missing(candidate, builder=builder, page_size=page_size)
            result = self._activate(
                candidate, projection_name=projection_name,
                builder_version=builder_version,
            )
        except Exception as error:
            self._record_rebuild_telemetry(
                kind=TelemetryKind.GRAPH_REBUILD_FAILED, started=started,
                projection_name=projection_name, error=error,
            )
            raise
        self._record_rebuild_telemetry(
            kind=TelemetryKind.GRAPH_REBUILD_SUCCEEDED, started=started,
            projection_name=projection_name, result=result,
        )
        return result
