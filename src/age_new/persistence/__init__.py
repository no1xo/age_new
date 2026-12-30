"""SQLite persistence foundation."""
from .backup import (
    BackupError,
    BackupIntegrityError,
    BackupMetadataError,
    SQLiteBackupMetadata,
    create_sqlite_backup,
    reconcile_sqlite_backup_pin_set,
    metadata_path_for,
    restore_sqlite_backup,
    restore_sqlite_backup_with_tombstone_replay,
)
from .agent_repository import AgentConcurrencyConflict, AgentRecord
from .artifact_access import ArtifactAccessDenied, ArtifactReadService
from .inference_image_inputs import ArtifactImageInputResolver, UnsupportedImageMediaType
from .artifact_backup_pins import (
    ArtifactBackupPinError, ArtifactBackupPinSet, ArtifactBackupPinStore,
)
from .artifact_retention import (
    ArtifactRetentionDecision, ArtifactRetentionError, ArtifactRetentionEvaluator,
)
from .artifact_maintenance import ArtifactMaintenanceDatabase, ArtifactMaintenanceError, ArtifactMaintenanceLock
from .artifact_purge import (
    ArtifactPurgeError, ArtifactPurgeFailure, ArtifactPurgeRun, ArtifactPurgeWorker,
)
from .artifact_catalog import (
    ArtifactCatalog, ArtifactCatalogConflict, ArtifactCatalogError,
    ArtifactObjectRecord, ArtifactObjectState, ArtifactReferenceRecord,
)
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
from .graph_projector import (
    EventGraphProjectionBuilder, GraphProjectionBatch, GraphProjectionConflict,
    GraphProjector,
)
from .graph_rebuild import (
    GraphProjectionGeneration, GraphProjectionRebuilder,
    ProjectionGenerationError, ProjectionGenerationIncomplete,
)
from .memory_repository import MemoryIdempotencyConflict, MemoryRecordConflict, MemoryRepository
from .tombstone_journal import (
    TombstoneJournal, TombstoneJournalEntry, TombstoneJournalError,
    replay_tombstone_journal,
)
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
from .credential_revocation import (CredentialRevocationConflict, CredentialRevocationRecord, CredentialRevocationRepository)
from .supervisor_inbox import (
    SupervisorAction,
    SupervisorDecision,
    SupervisorInboxRecord,
)

__all__ = [
    "ArtifactAccessDenied",
    "ArtifactBackupPinError",
    "ArtifactBackupPinSet",
    "ArtifactBackupPinStore",
    "ArtifactRetentionDecision",
    "ArtifactRetentionError",
    "ArtifactRetentionEvaluator",
    "ArtifactMaintenanceDatabase",
    "ArtifactMaintenanceDatabase",
    "ArtifactMaintenanceError",
    "ArtifactMaintenanceLock",
    "ArtifactPurgeError",
    "ArtifactPurgeFailure",
    "ArtifactPurgeRun",
    "ArtifactPurgeWorker",
    "ArtifactReadService",
    "ArtifactImageInputResolver",
    "UnsupportedImageMediaType",
    "ArtifactCatalog",
    "ArtifactCatalogConflict",
    "ArtifactCatalogError",
    "ArtifactObjectRecord",
    "ArtifactObjectState",
    "ArtifactReferenceRecord",
    "BackupError",
    "BackupIntegrityError",
    "BackupMetadataError",
    "SQLiteBackupMetadata",
    "create_sqlite_backup",
    "reconcile_sqlite_backup_pin_set",
    "metadata_path_for",
    "restore_sqlite_backup",
    "restore_sqlite_backup_with_tombstone_replay",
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
    "EventGraphProjectionBuilder",
    "EventTransport",
    "IdempotencyConflict",
    "MemoryIdempotencyConflict",
    "MemoryRecordConflict",
    "MemoryRepository",
    "TombstoneJournal",
    "TombstoneJournalEntry",
    "TombstoneJournalError",
    "replay_tombstone_journal",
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
    "CredentialRevocationConflict",
    "CredentialRevocationRecord",
    "CredentialRevocationRepository",
    "SupervisorAction",
    "SupervisorDecision",
    "SupervisorInboxRecord",
]
