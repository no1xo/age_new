"""Append-only event history and at-least-once outbox delivery records."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import sqlite3
from typing import Any

from age_new.domain.events import DomainEvent, JSONValue
from age_new.domain.ids import (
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


def _plain_json(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {key: _plain_json(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_plain_json(item) for item in value]
    return value


def _optional_id(identifier_type, value: str | None):
    return identifier_type(value) if value is not None else None


def _require_transaction(connection: sqlite3.Connection) -> None:
    if not connection.in_transaction:
        raise RuntimeError("event and outbox writes require an active unit-of-work transaction")


@dataclass(frozen=True, slots=True)
class OutboxRecord:
    event_id: EventId
    destination: str
    status: str
    attempts: int
    created_at: datetime
    delivered_at: datetime | None
    last_error: str | None


class EventStore:
    """Persists immutable event envelopes; updates/deletes are blocked by schema triggers."""

    def append(self, connection: sqlite3.Connection, event: DomainEvent) -> EventId:
        if not isinstance(event, DomainEvent):
            raise TypeError("event must be DomainEvent")
        _require_transaction(connection)
        payload_json = None
        if event.payload is not None:
            payload_json = json.dumps(
                _plain_json(event.payload),
                ensure_ascii=False,
                allow_nan=False,
                separators=(",", ":"),
                sort_keys=True,
            )

        connection.execute(
            """
            INSERT INTO events (
                event_id, event_type, schema_version, occurred_at, sequence,
                workspace_id, task_id, agent_id, tab_id, page_id,
                conversation_id, context_id, model_id, execution_session_id,
                parent_event_id, causation_id, payload_json, payload_ref
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(event.event_id),
                event.event_type,
                event.schema_version,
                event.timestamp.isoformat(),
                event.sequence,
                str(event.workspace_id) if event.workspace_id else None,
                str(event.task_id) if event.task_id else None,
                str(event.agent_id) if event.agent_id else None,
                str(event.tab_id) if event.tab_id else None,
                str(event.page_id) if event.page_id else None,
                str(event.conversation_id) if event.conversation_id else None,
                str(event.context_id) if event.context_id else None,
                str(event.model_id) if event.model_id else None,
                str(event.execution_session_id) if event.execution_session_id else None,
                str(event.parent_event_id) if event.parent_event_id else None,
                str(event.causation_id) if event.causation_id else None,
                payload_json,
                event.payload_ref,
            ),
        )
        return event.event_id

    def get(
        self, connection: sqlite3.Connection, event_id: EventId
    ) -> DomainEvent | None:
        if not isinstance(event_id, EventId):
            raise TypeError("event_id must be EventId")
        row = connection.execute(
            "SELECT * FROM events WHERE event_id = ?", (str(event_id),)
        ).fetchone()
        return self._from_row(row) if row is not None else None

    def list_for_task(
        self,
        connection: sqlite3.Connection,
        task_id: TaskId,
        *,
        after_sequence: int = 0,
        limit: int = 100,
    ) -> tuple[DomainEvent, ...]:
        if not isinstance(task_id, TaskId):
            raise TypeError("task_id must be TaskId")
        if (isinstance(after_sequence, bool) or not isinstance(after_sequence, int)
                or isinstance(limit, bool) or not isinstance(limit, int)
                or after_sequence < 0 or limit < 1):
            raise ValueError("after_sequence must be >= 0 and limit must be positive")
        rows = connection.execute(
            """
            SELECT * FROM events
            WHERE task_id = ? AND sequence > ?
            ORDER BY sequence ASC, event_id ASC
            LIMIT ?
            """,
            (str(task_id), after_sequence, limit),
        ).fetchall()
        return tuple(self._from_row(row) for row in rows)

    @staticmethod
    def _from_row(row: sqlite3.Row) -> DomainEvent:
        payload: Mapping[str, JSONValue] | None = None
        if row["payload_json"] is not None:
            payload = json.loads(row["payload_json"])
        return DomainEvent(
            event_id=EventId(row["event_id"]),
            event_type=row["event_type"],
            schema_version=row["schema_version"],
            timestamp=datetime.fromisoformat(row["occurred_at"]),
            sequence=row["sequence"],
            payload=payload,
            payload_ref=row["payload_ref"],
            workspace_id=_optional_id(WorkspaceId, row["workspace_id"]),
            task_id=_optional_id(TaskId, row["task_id"]),
            agent_id=_optional_id(AgentId, row["agent_id"]),
            tab_id=_optional_id(TabId, row["tab_id"]),
            page_id=_optional_id(PageId, row["page_id"]),
            conversation_id=_optional_id(ConversationId, row["conversation_id"]),
            context_id=_optional_id(ContextId, row["context_id"]),
            model_id=_optional_id(ModelId, row["model_id"]),
            execution_session_id=_optional_id(
                ExecutionSessionId, row["execution_session_id"]
            ),
            parent_event_id=_optional_id(EventId, row["parent_event_id"]),
            causation_id=_optional_id(EventId, row["causation_id"]),
        )


class OutboxRepository:
    """Tracks external event delivery separately from the append-only Event Store."""

    def enqueue(
        self,
        connection: sqlite3.Connection,
        event_id: EventId,
        destination: str,
    ) -> bool:
        if not isinstance(event_id, EventId):
            raise TypeError("event_id must be EventId")
        if not isinstance(destination, str) or not destination.strip():
            raise ValueError("destination must be non-empty")
        _require_transaction(connection)
        cursor = connection.execute(
            """
            INSERT INTO outbox (event_id, destination, created_at)
            VALUES (?, ?, ?)
            ON CONFLICT(event_id, destination) DO NOTHING
            """,
            (str(event_id), destination, datetime.now(timezone.utc).isoformat()),
        )
        return cursor.rowcount == 1

    def mark_delivered(
        self,
        connection: sqlite3.Connection,
        event_id: EventId,
        destination: str,
        *,
        delivered_at: datetime | None = None,
    ) -> bool:
        if not isinstance(event_id, EventId):
            raise TypeError("event_id must be EventId")
        if not isinstance(destination, str) or not destination.strip():
            raise ValueError("destination must be non-empty")
        _require_transaction(connection)
        completed_at = delivered_at or datetime.now(timezone.utc)
        if completed_at.tzinfo is None or completed_at.utcoffset() is None:
            raise ValueError("delivered_at must be timezone-aware")
        cursor = connection.execute(
            """
            UPDATE outbox
            SET status = 'delivered', delivered_at = ?
            WHERE event_id = ? AND destination = ? AND status = 'pending'
            """,
            (
                completed_at.astimezone(timezone.utc).isoformat(),
                str(event_id),
                destination,
            ),
        )
        if cursor.rowcount == 1:
            return True
        exists = connection.execute(
            "SELECT status FROM outbox WHERE event_id = ? AND destination = ?",
            (str(event_id), destination),
        ).fetchone()
        if exists is None:
            raise KeyError("outbox delivery record does not exist")
        return False

    def list_pending(
        self, connection: sqlite3.Connection, *, limit: int = 100
    ) -> tuple[OutboxRecord, ...]:
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError("limit must be a positive integer")
        rows = connection.execute(
            """
            SELECT * FROM outbox
            WHERE status = 'pending'
            ORDER BY created_at ASC, event_id ASC, destination ASC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return tuple(
            OutboxRecord(
                event_id=EventId(row["event_id"]),
                destination=row["destination"],
                status=row["status"],
                attempts=row["attempts"],
                created_at=datetime.fromisoformat(row["created_at"]),
                delivered_at=(
                    datetime.fromisoformat(row["delivered_at"])
                    if row["delivered_at"] is not None
                    else None
                ),
                last_error=row["last_error"],
            )
            for row in rows
        )
