"""Append-only event history and at-least-once outbox delivery records."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import sqlite3
from uuid import uuid4
from typing import Any

from age_new.domain.events import DomainEvent, JSONValue
from .graph_projector import EventGraphProjectionBuilder, GraphProjector
from .graph_repository import GraphRepository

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


class OutboxLeaseConflict(RuntimeError):
    """A worker attempted to acknowledge or release an expired/stale outbox lease."""


@dataclass(frozen=True, slots=True)
class OutboxRecord:
    event_id: EventId
    destination: str
    status: str
    attempts: int
    created_at: datetime
    delivered_at: datetime | None
    last_error: str | None
    lease_owner: str | None = None
    lease_token: str | None = None
    lease_until: datetime | None = None
    next_attempt_at: datetime | None = None


class EventStore:
    """Persists immutable event envelopes; updates/deletes are blocked by schema triggers."""

    @staticmethod
    def _validate_task_causality_sequence(
        connection: sqlite3.Connection, event: DomainEvent,
    ) -> None:
        """Task-local sequence orders causal events; sequences across Tasks are incomparable."""
        if event.task_id is None:
            return
        for attribute in ("parent_event_id", "causation_id"):
            referenced_event_id = getattr(event, attribute)
            if referenced_event_id is None:
                continue
            referenced = connection.execute(
                "SELECT task_id, sequence FROM events WHERE event_id = ?",
                (str(referenced_event_id),),
            ).fetchone()
            if (
                referenced is not None
                and referenced["task_id"] == str(event.task_id)
                and referenced["sequence"] >= event.sequence
            ):
                raise ValueError(
                    f"{attribute} must reference an earlier sequence in the same Task"
                )

    def append(self, connection: sqlite3.Connection, event: DomainEvent) -> EventId:
        if not isinstance(event, DomainEvent):
            raise TypeError("event must be DomainEvent")
        _require_transaction(connection)
        self._validate_task_causality_sequence(connection, event)
        if event.task_id is not None:
            latest = connection.execute(
                "SELECT COALESCE(MAX(sequence), 0) AS sequence FROM events WHERE task_id = ?",
                (str(event.task_id),),
            ).fetchone()
            expected_sequence = latest["sequence"] + 1
            if event.sequence != expected_sequence:
                raise ValueError(
                    "task event sequence must be the next contiguous value "
                    f"({expected_sequence})"
                )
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
        event_batch = EventGraphProjectionBuilder().build(
            event,
            existing_node_lookup=lambda node_id: GraphRepository().get_node(
                connection, node_id,
            ),
        )
        GraphProjector().apply(
            connection, event_batch,
            generation_id=GraphRepository.active_generation_id(connection),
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

    def list_tool_operation_prepared(
        self,
        connection: sqlite3.Connection,
        task_id: TaskId,
        operation_id: str,
    ) -> tuple[DomainEvent, ...]:
        if not isinstance(task_id, TaskId):
            raise TypeError("task_id must be TaskId")
        if not isinstance(operation_id, str) or not operation_id.strip():
            raise ValueError("operation_id must be a non-empty string")
        rows = connection.execute(
            """
            SELECT * FROM events
            WHERE task_id = ?
              AND event_type = 'tool.operation_prepared'
              AND json_extract(payload_json, '$.operation_id') = ?
            ORDER BY sequence ASC
            LIMIT 2
            """,
            (str(task_id), operation_id),
        ).fetchall()
        return tuple(self._from_row(row) for row in rows)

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
    """Tracks external delivery with expiring claims and fencing tokens."""

    @staticmethod
    def _require_transaction(connection: sqlite3.Connection) -> None:
        if not connection.in_transaction:
            raise RuntimeError("outbox writes require an active unit-of-work transaction")

    @staticmethod
    def _aware(value: datetime, name: str) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError(f"{name} must be timezone-aware")
        return value.astimezone(timezone.utc)

    @staticmethod
    def _validate_lease_key(
        event_id: EventId, destination: str, lease_token: str
    ) -> None:
        if not isinstance(event_id, EventId):
            raise TypeError("event_id must be EventId")
        if not isinstance(destination, str) or not destination.strip():
            raise ValueError("destination must be non-empty")
        if not isinstance(lease_token, str) or not lease_token.strip():
            raise ValueError("lease_token must be non-empty")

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
        self._require_transaction(connection)
        cursor = connection.execute(
            """
            INSERT INTO outbox (event_id, destination, created_at)
            VALUES (?, ?, ?)
            ON CONFLICT(event_id, destination) DO NOTHING
            """,
            (str(event_id), destination, datetime.now(timezone.utc).isoformat()),
        )
        return cursor.rowcount == 1

    def claim_pending(
        self,
        connection: sqlite3.Connection,
        *,
        worker_id: str,
        lease_duration: timedelta,
        limit: int = 100,
        now: datetime | None = None,
        destinations: tuple[str, ...] | None = None,
    ) -> tuple[OutboxRecord, ...]:
        self._require_transaction(connection)
        if not isinstance(worker_id, str) or not worker_id.strip():
            raise ValueError("worker_id must be non-empty")
        if not isinstance(lease_duration, timedelta) or lease_duration <= timedelta(0):
            raise ValueError("lease_duration must be a positive timedelta")
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError("limit must be a positive integer")
        if destinations is not None:
            if isinstance(destinations, str):
                raise TypeError("destinations must be a tuple of destination strings or None")
            destinations = tuple(destinations)
            if any(not isinstance(item, str) or not item.strip() for item in destinations):
                raise ValueError("destinations must contain non-empty strings")
            if len(destinations) != len(set(destinations)):
                raise ValueError("destinations must be unique")
            if not destinations:
                return ()
        current_time = self._aware(now or datetime.now(timezone.utc), "now")
        current_iso = current_time.isoformat()
        lease_until = (current_time + lease_duration).isoformat()
        destination_filter = ""
        query_params: list[object] = [current_iso, current_iso]
        if destinations is not None:
            placeholders = ", ".join("?" for _ in destinations)
            destination_filter = f" AND destination IN ({placeholders})"
            query_params.extend(destinations)
        query_params.append(limit)
        candidates = connection.execute(
            f"""
            SELECT event_id, destination FROM outbox
            WHERE status = 'pending'
              AND (next_attempt_at IS NULL OR next_attempt_at <= ?)
              AND (lease_until IS NULL OR lease_until <= ?)
              {destination_filter}
            ORDER BY created_at ASC, event_id ASC, destination ASC
            LIMIT ?
            """,
            tuple(query_params),
        ).fetchall()

        claimed = []
        for candidate in candidates:
            lease_token = str(uuid4())
            cursor = connection.execute(
                """
                UPDATE outbox
                SET lease_owner = ?, lease_token = ?, lease_until = ?, attempts = attempts + 1
                WHERE event_id = ? AND destination = ? AND status = 'pending'
                  AND (next_attempt_at IS NULL OR next_attempt_at <= ?)
                  AND (lease_until IS NULL OR lease_until <= ?)
                """,
                (
                    worker_id,
                    lease_token,
                    lease_until,
                    candidate["event_id"],
                    candidate["destination"],
                    current_iso,
                    current_iso,
                ),
            )
            if cursor.rowcount == 1:
                row = connection.execute(
                    "SELECT * FROM outbox WHERE event_id = ? AND destination = ?",
                    (candidate["event_id"], candidate["destination"]),
                ).fetchone()
                claimed.append(self._from_row(row))
        return tuple(claimed)

    def renew_lease(
        self,
        connection: sqlite3.Connection,
        event_id: EventId,
        destination: str,
        *,
        lease_token: str,
        lease_duration: timedelta,
        now: datetime | None = None,
    ) -> datetime:
        self._require_transaction(connection)
        self._validate_lease_key(event_id, destination, lease_token)
        if not isinstance(lease_duration, timedelta) or lease_duration <= timedelta(0):
            raise ValueError("lease_duration must be a positive timedelta")
        current_time = self._aware(now or datetime.now(timezone.utc), "now")
        new_expiry = current_time + lease_duration
        cursor = connection.execute(
            """
            UPDATE outbox SET lease_until = ?
            WHERE event_id = ? AND destination = ? AND status = 'pending'
              AND lease_token = ? AND lease_until > ?
            """,
            (
                new_expiry.isoformat(),
                str(event_id),
                destination,
                lease_token,
                current_time.isoformat(),
            ),
        )
        if cursor.rowcount != 1:
            raise OutboxLeaseConflict("outbox lease is missing, expired, or owned by another worker")
        return new_expiry

    def acknowledge(
        self,
        connection: sqlite3.Connection,
        event_id: EventId,
        destination: str,
        *,
        lease_token: str,
        delivered_at: datetime | None = None,
        now: datetime | None = None,
    ) -> bool:
        self._require_transaction(connection)
        self._validate_lease_key(event_id, destination, lease_token)
        current_time = self._aware(now or datetime.now(timezone.utc), "now")
        completed_at = self._aware(delivered_at or current_time, "delivered_at")
        cursor = connection.execute(
            """
            UPDATE outbox
            SET status = 'delivered', delivered_at = ?,
                lease_owner = NULL, lease_token = NULL, lease_until = NULL
            WHERE event_id = ? AND destination = ? AND status = 'pending'
              AND lease_token = ? AND lease_until > ?
            """,
            (
                completed_at.isoformat(),
                str(event_id),
                destination,
                lease_token,
                current_time.isoformat(),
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
        if exists["status"] == "delivered":
            return False
        raise OutboxLeaseConflict("outbox lease is missing, expired, or owned by another worker")

    def release_for_retry(
        self,
        connection: sqlite3.Connection,
        event_id: EventId,
        destination: str,
        *,
        lease_token: str,
        next_attempt_at: datetime,
        error_code: str,
        now: datetime | None = None,
    ) -> None:
        self._require_transaction(connection)
        self._validate_lease_key(event_id, destination, lease_token)
        current_time = self._aware(now or datetime.now(timezone.utc), "now")
        retry_time = self._aware(next_attempt_at, "next_attempt_at")
        if not isinstance(error_code, str) or not error_code.strip():
            raise ValueError("error_code must be non-empty")
        cursor = connection.execute(
            """
            UPDATE outbox
            SET last_error = ?, next_attempt_at = ?,
                lease_owner = NULL, lease_token = NULL, lease_until = NULL
            WHERE event_id = ? AND destination = ? AND status = 'pending'
              AND lease_token = ? AND lease_until > ?
            """,
            (
                error_code,
                retry_time.isoformat(),
                str(event_id),
                destination,
                lease_token,
                current_time.isoformat(),
            ),
        )
        if cursor.rowcount != 1:
            raise OutboxLeaseConflict("outbox lease is missing, expired, or owned by another worker")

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
        return tuple(self._from_row(row) for row in rows)

    @staticmethod
    def _from_row(row: sqlite3.Row) -> OutboxRecord:
        return OutboxRecord(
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
            lease_owner=row["lease_owner"],
            lease_token=row["lease_token"],
            lease_until=(
                datetime.fromisoformat(row["lease_until"])
                if row["lease_until"] is not None
                else None
            ),
            next_attempt_at=(
                datetime.fromisoformat(row["next_attempt_at"])
                if row["next_attempt_at"] is not None
                else None
            ),
        )
