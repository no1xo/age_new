"""SQLite persistence foundation."""
from .checkpoint_store import Checkpoint, CheckpointIntegrityError, CheckpointStore
from .database import (
    MigrationError,
    MigrationIntegrityError,
    SchemaVersionError,
    SQLiteDatabase,
    SQLiteUnitOfWork,
)
from .event_store import EventStore, OutboxRecord, OutboxRepository
from .operation_journal import (
    IdempotencyConflict,
    OperationIntent,
    OperationJournal,
    OperationRecord,
    OperationStateConflict,
    OperationStatus,
)
from .task_repository import ConcurrencyConflict, TaskRecord

__all__ = [
    "Checkpoint",
    "CheckpointIntegrityError",
    "CheckpointStore",
    "ConcurrencyConflict",
    "EventStore",
    "IdempotencyConflict",
    "MigrationError",
    "MigrationIntegrityError",
    "OperationIntent",
    "OperationJournal",
    "OperationRecord",
    "OperationStateConflict",
    "OperationStatus",
    "OutboxRecord",
    "OutboxRepository",
    "SQLiteDatabase",
    "SQLiteUnitOfWork",
    "SchemaVersionError",
    "TaskRecord",
]
