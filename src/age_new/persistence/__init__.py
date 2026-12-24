"""SQLite persistence foundation."""
from .database import (
    MigrationError,
    MigrationIntegrityError,
    SchemaVersionError,
    SQLiteDatabase,
    SQLiteUnitOfWork,
)
from .event_store import EventStore, OutboxRecord, OutboxRepository
from .task_repository import ConcurrencyConflict, TaskRecord

__all__ = [
    "ConcurrencyConflict",
    "EventStore",
    "MigrationError",
    "MigrationIntegrityError",
    "OutboxRecord",
    "OutboxRepository",
    "SQLiteDatabase",
    "SQLiteUnitOfWork",
    "TaskRecord",
    "SchemaVersionError",
]
