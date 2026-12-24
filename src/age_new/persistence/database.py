"""SQLite connection lifecycle, migration runner, and transaction boundary."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
from typing import Iterator

from age_new.domain.events import DomainEvent
from age_new.domain.ids import EventId, TaskId
from age_new.domain.tasks import Task

from .migrations import MIGRATIONS, Migration
from .task_repository import TaskRecord


class MigrationError(RuntimeError):
    """Base error for an unsafe or invalid schema migration state."""


class MigrationIntegrityError(MigrationError):
    """An applied migration no longer matches its recorded identity/checksum."""


class SchemaVersionError(MigrationError):
    """The database schema is newer than this application understands."""


class SQLiteDatabase:
    def __init__(self, path: str | Path, *, busy_timeout_ms: int = 5_000) -> None:
        if str(path) == ":memory:":
            raise ValueError("file-backed SQLite is required for per-transaction connections")
        if busy_timeout_ms < 1:
            raise ValueError("busy_timeout_ms must be positive")
        self.path = Path(path)
        self.busy_timeout_ms = busy_timeout_ms
        self._initialized = False
        self._validate_migration_catalog(MIGRATIONS)

    @staticmethod
    def _validate_migration_catalog(migrations: tuple[Migration, ...]) -> None:
        versions = [item.version for item in migrations]
        if versions != sorted(versions) or len(versions) != len(set(versions)):
            raise MigrationIntegrityError("migration versions must be unique and ordered")
        if versions and versions != list(range(1, versions[-1] + 1)):
            raise MigrationIntegrityError("migration versions must be contiguous from 1")
        for migration in migrations:
            if migration.version < 1 or not migration.migration_id.strip() or not migration.statements:
                raise MigrationIntegrityError("migration metadata and statements must be non-empty")

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(
            self.path,
            timeout=self.busy_timeout_ms / 1_000,
            isolation_level=None,
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute(f"PRAGMA busy_timeout = {self.busy_timeout_ms}")
        connection.execute("PRAGMA synchronous = FULL")
        return connection

    def initialize(self) -> None:
        connection = self._connect()
        try:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version INTEGER PRIMARY KEY,
                    migration_id TEXT NOT NULL UNIQUE,
                    checksum TEXT NOT NULL,
                    applied_at TEXT NOT NULL
                )
                """
            )
            connection.execute("BEGIN IMMEDIATE")
            applied_rows = connection.execute(
                "SELECT version, migration_id, checksum FROM schema_migrations ORDER BY version"
            ).fetchall()
            applied = {row["version"]: row for row in applied_rows}
            latest_supported = MIGRATIONS[-1].version if MIGRATIONS else 0
            supported_versions = {migration.version for migration in MIGRATIONS}
            unknown_versions = set(applied) - supported_versions
            if any(version > latest_supported for version in unknown_versions):
                raise SchemaVersionError(
                    "database schema is newer than this application supports"
                )
            if unknown_versions:
                raise MigrationIntegrityError(
                    f"database contains unknown migration versions: {sorted(unknown_versions)}"
                )

            for migration in MIGRATIONS:
                existing = applied.get(migration.version)
                if existing is not None:
                    if (
                        existing["migration_id"] != migration.migration_id
                        or existing["checksum"] != migration.checksum
                    ):
                        raise MigrationIntegrityError(
                            f"applied migration {migration.version} does not match this build"
                        )
                    continue

                for statement in migration.statements:
                    connection.execute(statement)
                connection.execute(
                    """
                    INSERT INTO schema_migrations
                        (version, migration_id, checksum, applied_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    (
                        migration.version,
                        migration.migration_id,
                        migration.checksum,
                        datetime.now(timezone.utc).isoformat(),
                    ),
                )
            connection.commit()
            self._initialized = True
        except BaseException:
            if connection.in_transaction:
                connection.rollback()
            raise
        finally:
            connection.close()

    @contextmanager
    def transaction(self) -> Iterator[SQLiteUnitOfWork]:
        if not self._initialized:
            raise RuntimeError("database.initialize() must complete before transactions")
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            yield SQLiteUnitOfWork(connection)
            connection.commit()
        except BaseException:
            if connection.in_transaction:
                connection.rollback()
            raise
        finally:
            connection.close()


class SQLiteUnitOfWork:
    """One SQLite transaction shared by domain writes, events, and outbox rows."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        from .event_store import EventStore, OutboxRepository
        from .task_repository import TaskRepository

        self.connection = connection
        self.events = EventStore()
        self.outbox = OutboxRepository()
        self._tasks = TaskRepository()

    def append_event(self, event: DomainEvent) -> EventId:
        return self.events.append(self.connection, event)

    def enqueue_outbox(self, event_id: EventId, destination: str) -> bool:
        return self.outbox.enqueue(self.connection, event_id, destination)

    @staticmethod
    def _validate_task_event(task: Task, event: DomainEvent) -> None:
        if not isinstance(task, Task):
            raise TypeError("task must be Task")
        if not isinstance(event, DomainEvent):
            raise TypeError("event must be DomainEvent")
        if event.task_id != task.contract.task_id:
            raise ValueError("task event task_id must match the persisted task")
        if event.workspace_id != task.contract.workspace_id:
            raise ValueError("task event workspace_id must match the task contract")

    def _enqueue_destinations(
        self, event_id: EventId, destinations: tuple[str, ...]
    ) -> None:
        if isinstance(destinations, str):
            raise TypeError("outbox_destinations must be a sequence of destination strings")
        for destination in destinations:
            self.outbox.enqueue(self.connection, event_id, destination)

    def create_task(
        self,
        task: Task,
        event: DomainEvent,
        *,
        outbox_destinations: tuple[str, ...] = (),
    ) -> TaskRecord:
        self._validate_task_event(task, event)
        record = self._tasks.create(self.connection, task)
        self.events.append(self.connection, event)
        self._enqueue_destinations(event.event_id, outbox_destinations)
        return record

    def update_task(
        self,
        task: Task,
        event: DomainEvent,
        *,
        expected_version: int,
        outbox_destinations: tuple[str, ...] = (),
    ) -> TaskRecord:
        self._validate_task_event(task, event)
        record = self._tasks.update(
            self.connection, task, expected_version=expected_version
        )
        self.events.append(self.connection, event)
        self._enqueue_destinations(event.event_id, outbox_destinations)
        return record

    def get_task(self, task_id: TaskId) -> TaskRecord | None:
        return self._tasks.get(self.connection, task_id)
