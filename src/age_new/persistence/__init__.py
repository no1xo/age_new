"""SQLite persistence foundation."""
from .database import (
    MigrationError,
    MigrationIntegrityError,
    SchemaVersionError,
    SQLiteDatabase,
    SQLiteUnitOfWork,
)
from .event_store import EventStore, OutboxRecord, OutboxRepository

__all__ = [
    "EventStore",
    "MigrationError",
    "MigrationIntegrityError",
    "OutboxRecord",
    "OutboxRepository",
    "SQLiteDatabase",
    "SQLiteUnitOfWork",
    "SchemaVersionError",
]
