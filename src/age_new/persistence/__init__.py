"""SQLite persistence foundation."""
from .backup import (
    BackupError,
    BackupIntegrityError,
    BackupMetadataError,
    SQLiteBackupMetadata,
    create_sqlite_backup,
    metadata_path_for,
    restore_sqlite_backup,
)
from .agent_repository import AgentConcurrencyConflict, AgentRecord
from .checkpoint_store import Checkpoint, CheckpointIntegrityError, CheckpointStore
from .database import (
    MigrationError,
    MigrationIntegrityError,
    SchemaVersionError,
    SQLiteDatabase,
    SQLiteUnitOfWork,
)
from .event_store import EventStore, OutboxLeaseConflict, OutboxRecord, OutboxRepository
from .graph_repository import GraphRecordConflict, GraphRepository
from .graph_projector import GraphProjectionBatch, GraphProjectionConflict, GraphProjector
from .graph_rebuild import (\n    GraphProjectionGeneration, GraphProjectionRebuilder,\n    ProjectionGenerationError, ProjectionGenerationIncomplete,\n)\nfrom .memory_repository import MemoryIdempotencyConflict, MemoryRecordConflict, MemoryRepository
from .context_retrieval import ContextRetrievalEngine
from .outbox_dispatcher import DispatchResult, EventTransport, OutboxDispatcher
from .recovery import RecoveryDisposition, RecoveryPlan, RecoveryPlanner
from .recovery_scheduler import (
    DeferredRecovery,
    RecoveryBlocker,
    RecoveryCandidate,
    RecoverySchedule,
    RecoveryScheduler,
)
from .operation_journal import (
    IdempotencyConflict,
    OperationIntent,
    OperationJournal,
    OperationRecord,
    OperationStateConflict,
    OperationStatus,
)
from .task_repository import ConcurrencyConflict, TaskRecord
from .task_lease_repository import TaskLeaseRecord
from .resource_lease_repository import ResourceLeaseRecord
from .supervisor_inbox import (
    SupervisorAction,
    SupervisorDecision,
    SupervisorInboxRecord,
)

__all__ = [
    "BackupError",
    "BackupIntegrityError",
    "BackupMetadataError",
    "SQLiteBackupMetadata",
    "create_sqlite_backup",
    "metadata_path_for",
    "restore_sqlite_backup",
    "AgentConcurrencyConflict",
    "AgentRecord",
    "Checkpoint",
    "CheckpointIntegrityError",
    "CheckpointStore",
    "ConcurrencyConflict",
    "ContextRetrievalEngine",
    "DispatchResult",
    "EventStore",
    "GraphProjectionBatch",
    "GraphProjectionGeneration",
    "GraphProjectionRebuilder",
    "ProjectionGenerationError",
    "ProjectionGenerationIncomplete",
    "GraphProjectionConflict",
    "GraphProjector",
    "GraphRecordConflict",
    "GraphRepository",
    "EventTransport",
    "IdempotencyConflict",
    "MemoryIdempotencyConflict",
    "MemoryRecordConflict",
    "MemoryRepository",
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
    "DeferredRecovery",
    "RecoveryBlocker",
    "RecoveryCandidate",
    "RecoverySchedule",
    "RecoveryScheduler",
    "SQLiteDatabase",
    "SQLiteUnitOfWork",
    "SchemaVersionError",
    "TaskRecord",
    "TaskLeaseRecord",
    "ResourceLeaseRecord",
    "SupervisorAction",
    "SupervisorDecision",
    "SupervisorInboxRecord",
]
