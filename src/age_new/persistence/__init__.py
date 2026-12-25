"""SQLite persistence foundation."""
from .checkpoint_store import Checkpoint, CheckpointIntegrityError, CheckpointStore
from .database import (
    MigrationError,
    MigrationIntegrityError,
    SchemaVersionError,
    SQLiteDatabase,
    SQLiteUnitOfWork,
)
from .event_store import EventStore, OutboxLeaseConflict, OutboxRecord, OutboxRepository
from .outbox_dispatcher import DispatchResult, EventTransport, OutboxDispatcher
from .recovery import RecoveryDisposition, RecoveryPlan, RecoveryPlanner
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
    "DispatchResult",
    "EventStore",
    "EventTransport",
    "IdempotencyConflict",
    "MigrationError",
    "MigrationIntegrityError",
    "OperationIntent",
    "OperationJournal",
    "OperationRecord",
    "OperationStateConflict",
    "OperationStatus",
    "OutboxDispatcher",
    "OutboxLeaseConflict",
    "OutboxRecord",
    "OutboxRepository",
    "RecoveryDisposition",
    "RecoveryPlan",
    "RecoveryPlanner",
    "SQLiteDatabase",
    "SQLiteUnitOfWork",
    "SchemaVersionError",
    "TaskRecord",
]
