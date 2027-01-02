"""SQLite connection lifecycle, migration runner, and transaction boundary."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
from hashlib import sha256
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
from typing import Iterator

from age_new.domain.agents import Agent, AgentState, AgentTransitionCause
from age_new.domain.events import DomainEvent
from age_new.domain.ids import AgentId, CheckpointId, ConversationId, EventId, LeaseId, MemoryId, OperationId, TabId, TaskId, WorkflowId, WorkspaceId
from age_new.domain.tasks import Task, TaskState
from age_new.domain.leases import LeaseStatus
from age_new.task_graph import TaskGraphResolver
from age_new.domain.graph import GraphEdge, GraphNode, ScopeRef, ScopeType
from age_new.domain.memory import MemoryRecord, MemoryStatus

from .artifact_catalog import ArtifactCatalog
from .checkpoint_store import Checkpoint, CheckpointStore
from .migrations import MIGRATIONS, Migration
from .operation_journal import (
    OperationEnvelopeIntegrityError,
    OperationExecutionEnvelope,
    OperationIntent,
    OperationJournal,
    OperationRecord,
    OperationStatus,
)
from .task_repository import TaskRecord
from .agent_repository import AgentRecord
from .tombstone_journal import (
    TombstoneJournal, TombstoneJournalError, replay_tombstone_journal,
)


class MigrationError(RuntimeError):
    """Base error for an unsafe or invalid schema migration state."""


class MigrationIntegrityError(MigrationError):
    """An applied migration no longer matches its recorded identity/checksum."""


class SchemaVersionError(MigrationError):
    """The database schema is newer than this application understands."""


class SQLiteDatabase:
    def __init__(
        self, path: str | Path, *, busy_timeout_ms: int = 5_000,
        tombstone_journal: TombstoneJournal | None = None,
    ) -> None:
        if str(path) == ":memory:":
            raise ValueError("file-backed SQLite is required for per-transaction connections")
        if busy_timeout_ms < 1:
            raise ValueError("busy_timeout_ms must be positive")
        self.path = Path(path)
        self.busy_timeout_ms = busy_timeout_ms
        if tombstone_journal is not None:
            if not isinstance(tombstone_journal, TombstoneJournal):
                raise TypeError("tombstone_journal must be TombstoneJournal")
            if tombstone_journal.path.resolve() == self.path.resolve():
                raise ValueError("tombstone journal must not be the SQLite database file")
            journal_parent = tombstone_journal.path.parent.resolve()
            database_parent = self.path.parent.resolve()
            if (
                journal_parent == database_parent
                or journal_parent.is_relative_to(database_parent)
                or database_parent.is_relative_to(journal_parent)
            ):
                raise ValueError("tombstone journal directory must be separate from the SQLite database directory")
        self.tombstone_journal = tombstone_journal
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
        if self.tombstone_journal is not None:
            try:
                replay_tombstone_journal(self, self.tombstone_journal)
            except BaseException:
                self._initialized = False
                raise

    @contextmanager
    def transaction(self) -> Iterator[SQLiteUnitOfWork]:
        if not self._initialized:
            raise RuntimeError("database.initialize() must complete before transactions")
        connection = self._connect()
        unit_of_work = None
        try:
            connection.execute("BEGIN IMMEDIATE")
            unit_of_work = SQLiteUnitOfWork(
                connection, tombstone_journal=self.tombstone_journal,
            )
            yield unit_of_work
            if unit_of_work._tombstone_journal_failed or (
                unit_of_work._tombstone_journal_pending
                and not unit_of_work._tombstone_journal_complete
            ):
                raise TombstoneJournalError(
                    "tombstone journal operation is incomplete; transaction cannot commit"
                )
            connection.commit()
        except BaseException:
            if connection.in_transaction:
                connection.rollback()
            if unit_of_work is not None and (
                unit_of_work._tombstone_journal_pending
                or unit_of_work._tombstone_journal_failed
            ):
                self._initialized = False
            raise
        finally:
            connection.close()


class SQLiteUnitOfWork:
    """One SQLite transaction shared by domain writes, events, and outbox rows."""

    def __init__(
        self, connection: sqlite3.Connection, *,
        tombstone_journal: TombstoneJournal | None = None,
    ) -> None:
        from .event_store import EventStore, OutboxRepository
        from .graph_repository import GraphRepository
        from .graph_projector import GraphProjector
        from .memory_repository import MemoryRepository
        from .context_retrieval import ContextRetrievalEngine
        from .task_repository import TaskRepository
        from .agent_repository import AgentRepository
        from .task_lease_repository import TaskLeaseRepository
        from .supervisor_inbox import SupervisorInboxRepository
        from .resource_lease_repository import ResourceLeaseRepository

        self.connection = connection
        self.artifacts = ArtifactCatalog()
        self.tombstone_journal = tombstone_journal
        self._tombstone_journal_pending = False
        self._tombstone_journal_failed = False
        self._tombstone_journal_complete = False
        self.events = EventStore()
        self.graph = GraphRepository()
        self.graph_projector = GraphProjector(self.graph)
        self.memories = MemoryRepository()
        self.context_retrieval = ContextRetrievalEngine(self.graph)
        self.outbox = OutboxRepository()
        self.checkpoints = CheckpointStore()
        self.operations = OperationJournal()
        self._tasks = TaskRepository()
        self._agents = AgentRepository()
        self._task_leases = TaskLeaseRepository()
        self.supervisor_inbox = SupervisorInboxRepository()
        self._resource_leases = ResourceLeaseRepository()


    def get_resource_lease(self, lease_id):
        return self._resource_leases.get(self.connection, lease_id)

    @staticmethod
    def _validate_credential_ref(credential_ref: str) -> None:
        if (
            not isinstance(credential_ref, str)
            or len(credential_ref) != 64
            or any(char not in "0123456789abcdef" for char in credential_ref)
        ):
            raise ValueError("credential_ref must be a lowercase SHA-256 digest")

    def get_credential_revocation_state(self, credential_ref: str) -> str | None:
        self._validate_credential_ref(credential_ref)
        row = self.connection.execute(
            "SELECT state FROM credential_revocations WHERE credential_ref = ?",
            (credential_ref,),
        ).fetchone()
        return row["state"] if row is not None else None

    def set_credential_revocation_state(
        self, credential_ref: str, state: str, *, at: datetime,
    ) -> str:
        self._validate_credential_ref(credential_ref)
        if state not in {"pending", "revoked"}:
            raise ValueError("credential revocation state must be pending or revoked")
        if not isinstance(at, datetime) or at.tzinfo is None or at.utcoffset() is None:
            raise ValueError("credential revocation timestamp must be timezone-aware")
        timestamp = at.astimezone(timezone.utc).isoformat()
        self.connection.execute(
            """
            INSERT INTO credential_revocations
                (credential_ref, state, created_at, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT (credential_ref) DO UPDATE SET
                state = CASE
                    WHEN credential_revocations.state = 'revoked' THEN 'revoked'
                    ELSE excluded.state
                END,
                updated_at = excluded.updated_at
            """,
            (credential_ref, state, timestamp, timestamp),
        )
        return self.get_credential_revocation_state(credential_ref)

    def resource_kind_for(self, workspace_id, resource_id):
        return self._resource_leases.resource_kind_for(
            self.connection, workspace_id, resource_id,
        )

    def active_resource_leases(self, workspace_id, resource_id):
        return self._resource_leases.active_for_resource(
            self.connection, workspace_id, resource_id,
        )

    def active_resource_leases_for_task(self, task_id):
        return self._resource_leases.active_for_task(self.connection, task_id)

    def next_resource_fencing_token(self, workspace_id, resource_id):
        return self._resource_leases.next_fencing_token(
            self.connection, workspace_id, resource_id,
        )

    def create_resource_lease(self, lease):
        return self._resource_leases.create(self.connection, lease)

    def update_resource_lease(self, lease, *, expected_version):
        return self._resource_leases.update(
            self.connection, lease, expected_version=expected_version,
        )

    def due_resource_leases(self, *, now, limit):
        return self._resource_leases.due(
            self.connection, now=now, limit=limit,
        )

    def revoke_resource_leases_for_task(
        self,
        task_id: TaskId,
        *,
        at: datetime,
        reason: str,
        outbox_destinations: tuple[str, ...] = (),
    ):
        if not isinstance(task_id, TaskId):
            raise TypeError("task_id must be TaskId")
        if not isinstance(at, datetime) or at.tzinfo is None or at.utcoffset() is None:
            raise ValueError("resource lease revocation time must be timezone-aware")
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("resource lease revocation reason must be non-empty")
        revoked = []
        for current in self._resource_leases.active_for_task(self.connection, task_id):
            closed = current.lease.close(LeaseStatus.REVOKED, at=at)
            updated = self._resource_leases.update(
                self.connection, closed, expected_version=current.version,
            )
            event = DomainEvent.now(
                event_type="resource.lease_revoked",
                sequence=self.next_task_event_sequence(task_id),
                payload={
                    "lease_id": str(closed.lease_id),
                    "resource_id": str(closed.resource_id),
                    "resource_kind": closed.resource_kind.value,
                    "access_mode": closed.access_mode.value,
                    "fencing_token": closed.fencing_token,
                    "status": closed.status.value,
                    "reason": reason,
                },
                workspace_id=closed.workspace_id,
                task_id=closed.task_id,
                agent_id=closed.agent_id,
                execution_session_id=closed.execution_session_id,
            )
            self.append_event(event, outbox_destinations=outbox_destinations)
            revoked.append(updated)
        return tuple(revoked)

    def get_supervisor_decision(self, event_id: EventId):
        return self.supervisor_inbox.get(self.connection, event_id)

    def record_supervisor_decision(self, decision):
        return self.supervisor_inbox.create(self.connection, decision)

    def _register_artifact_reference_uri(
        self,
        uri: str,
        *,
        owner_type: str,
        owner_id: str,
        scope: ScopeRef,
        created_at: datetime,
    ):
        """Catalog a canonical SHA-256 URI after its object has been published."""
        if not uri.startswith("sha256:"):
            return None
        digest = uri.removeprefix("sha256:")
        artifact = self.artifacts.get_object(self.connection, digest)
        if artifact is None:
            raise KeyError(f"{owner_type} artifact must be registered before owner commit")
        return self.artifacts.create_reference(
            self.connection,
            artifact.reference,
            owner_type=owner_type,
            owner_id=owner_id,
            scope=scope,
            created_at=created_at,
        )

    def _append_event_with_artifact_reference(self, event: DomainEvent) -> EventId:
        """Append an event and its canonical artifact reference atomically."""
        self.connection.execute("SAVEPOINT event_artifact_reference")
        try:
            event_id = self.events.append(self.connection, event)
            if event.payload_ref is not None:
                if event.agent_id is not None:
                    scope = ScopeRef(ScopeType.AGENT_LOCAL, event.agent_id)
                elif event.task_id is not None:
                    scope = ScopeRef(ScopeType.TASK, event.task_id)
                elif event.workspace_id is not None:
                    scope = ScopeRef(ScopeType.WORKSPACE, event.workspace_id)
                else:
                    scope = ScopeRef(ScopeType.GLOBAL)
                self._register_artifact_reference_uri(
                    event.payload_ref,
                    owner_type="event",
                    owner_id=str(event.event_id),
                    scope=scope,
                    created_at=event.timestamp,
                )
        except BaseException:
            self.connection.execute("ROLLBACK TO SAVEPOINT event_artifact_reference")
            self.connection.execute("RELEASE SAVEPOINT event_artifact_reference")
            raise
        self.connection.execute("RELEASE SAVEPOINT event_artifact_reference")
        return event_id

    def append_event(self, event: DomainEvent) -> EventId:
        return self._append_event_with_artifact_reference(event)

    def apply_graph_projection(self, batch) -> bool:
        return self.graph_projector.apply(self.connection, batch)

    def retrieve_context(self, request):
        return self.context_retrieval.retrieve(self.connection, request)

    def enqueue_outbox(self, event_id: EventId, destination: str) -> bool:
        return self.outbox.enqueue(self.connection, event_id, destination)

    def delete_memory(
        self, memory_id: MemoryId, *, at: datetime, reason: str,
        outbox_destinations: tuple[str, ...] = (),
    ) -> MemoryRecord:
        """Durably journal a full tombstone before committing its event and outbox rows."""
        if self.tombstone_journal is None:
            raise RuntimeError("memory deletion requires a configured durable tombstone journal")
        if not isinstance(memory_id, MemoryId):
            raise TypeError("memory_id must be MemoryId")
        if not isinstance(at, datetime) or at.tzinfo is None or at.utcoffset() is None:
            raise ValueError("deletion time must be timezone-aware")
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("deletion reason must be non-empty")
        if not isinstance(outbox_destinations, tuple):
            raise TypeError("outbox_destinations must be a tuple")
        latest = self.memories.get_latest(
            self.connection, memory_id, include_tombstoned=True,
        )
        if latest is None:
            raise KeyError("memory identity does not exist")
        if latest.status is MemoryStatus.TOMBSTONED:
            entries = self.tombstone_journal.read_all()
            if not any(
                item.tombstone.memory_id == memory_id
                and item.tombstone.record_version == latest.record_version
                for item in entries
            ):
                raise TombstoneJournalError("existing database tombstone has no durable journal entry")
            self.artifacts.revoke_references_for_owner(
                self.connection, owner_type="memory", owner_id=str(memory_id),
                revoked_at=latest.created_at,
            )
            return latest

        version = latest.record_version + 1
        key_suffix = sha256(str(memory_id).encode("utf-8")).hexdigest()[:32]
        tombstone = replace(
            latest, record_version=version, claim="deleted",
            created_at=at, observed_at=at, created_by="system:deletion",
            idempotency_key=f"tombstone-{key_suffix}-{version}",
            status=MemoryStatus.TOMBSTONED, supersedes=None, retracts=None,
        )
        identities = {}
        if latest.scope.scope_type is ScopeType.WORKSPACE:
            identities["workspace_id"] = latest.scope.scope_id
        elif latest.scope.scope_type is ScopeType.TASK:
            identities["task_id"] = latest.scope.scope_id
        elif latest.scope.scope_type is ScopeType.AGENT_LOCAL:
            identities["agent_id"] = latest.scope.scope_id
        sequence = (
            self.next_task_event_sequence(latest.scope.scope_id)
            if latest.scope.scope_type is ScopeType.TASK else 1
        )
        event = DomainEvent(
            event_id=EventId.new(), event_type="memory.tombstoned",
            schema_version=1, timestamp=at, sequence=sequence,
            payload={
                "memory_id": str(memory_id), "record_version": version,
                "reason": reason.strip(),
            },
            **identities,
        )
        try:
            self.tombstone_journal.append(
                tombstone, event, outbox_destinations=outbox_destinations,
            )
        except BaseException:
            self._tombstone_journal_failed = True
            raise
        self._tombstone_journal_pending = True
        self.memories.append(self.connection, tombstone)
        self.artifacts.revoke_references_for_owner(
            self.connection, owner_type="memory", owner_id=str(memory_id),
            revoked_at=at,
        )
        self._append_event_with_artifact_reference(event)
        self._enqueue_destinations(event.event_id, outbox_destinations)
        self._tombstone_journal_complete = True
        return tombstone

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

    def _validate_agent_event(
        self,
        agent: Agent,
        event: DomainEvent,
        *,
        expected_event_type: str,
        task_id: TaskId | None = None,
    ) -> None:
        if not isinstance(agent, Agent):
            raise TypeError("agent must be Agent")
        if not isinstance(event, DomainEvent):
            raise TypeError("event must be DomainEvent")
        contract = agent.contract
        if (
            event.agent_id != contract.agent_id
            or event.workspace_id != contract.workspace_id
            or event.tab_id != contract.tab_id
            or event.conversation_id != contract.conversation_id
        ):
            raise ValueError("Agent event identity and scope must match the persisted Agent")
        if task_id is None:
            if event.sequence != agent.version:
                raise ValueError("non-task Agent event sequence must equal the Agent version")
        else:
            expected_sequence = self.next_task_event_sequence(task_id)
            if event.sequence != expected_sequence:
                raise ValueError("task-associated Agent event must use the next Task event sequence")
        if event.event_type != expected_event_type:
            raise ValueError(f"Agent event type must be {expected_event_type}")
        if event.task_id != task_id:
            raise ValueError("Agent event task_id must match the lifecycle transition")

    def next_task_event_sequence(self, task_id: TaskId) -> int:
        if not isinstance(task_id, TaskId):
            raise TypeError("task_id must be TaskId")
        row = self.connection.execute(
            "SELECT COALESCE(MAX(sequence), 0) + 1 AS next_sequence FROM events WHERE task_id = ?",
            (str(task_id),),
        ).fetchone()
        return row["next_sequence"]

    def create_agent(
        self,
        agent: Agent,
        event: DomainEvent,
        *,
        outbox_destinations: tuple[str, ...] = (),
    ) -> AgentRecord:
        self._validate_agent_event(
            agent, event, expected_event_type="agent.created",
        )
        if event.task_id is not None:
            raise ValueError("agent.created event cannot reference a task")
        record = self._agents.create(self.connection, agent)
        self._append_event_with_artifact_reference(event)
        self._enqueue_destinations(event.event_id, outbox_destinations)
        return record

    def update_agent(
        self,
        agent: Agent,
        event: DomainEvent,
        *,
        expected_version: int,
        cause: AgentTransitionCause,
        task_id: TaskId | None = None,
        task_ownership_reconciled: bool = False,
        outbox_destinations: tuple[str, ...] = (),
    ) -> AgentRecord:
        self._validate_agent_event(
            agent, event, expected_event_type="agent.state_changed", task_id=task_id,
        )
        task_causes = {
            AgentTransitionCause.TASK_ASSIGNED,
            AgentTransitionCause.TASK_FINISHED,
            AgentTransitionCause.TASK_WAITING,
            AgentTransitionCause.TASK_DETACHED,
            AgentTransitionCause.TASK_BLOCKED,
            AgentTransitionCause.TASK_UNBLOCKED,
            AgentTransitionCause.TASK_REQUEUED,
            AgentTransitionCause.TASK_LEASE_EXPIRED,
        }
        if cause in task_causes:
            if task_id is None:
                raise ValueError("task-related Agent transitions require TaskId")
            task_record = self.get_task(task_id)
            if task_record is None:
                raise ValueError("Agent task transition requires an existing durable Task")
            if task_record.task.contract.workspace_id != agent.contract.workspace_id:
                raise ValueError("Agent and Task must share workspace scope")
            if cause is AgentTransitionCause.TASK_ASSIGNED:
                if task_record.task.state is not TaskState.ASSIGNED:
                    raise ValueError("Task must be in Assigned state before Agent activation")
                if task_record.task.assigned_agent_id != agent.contract.agent_id:
                    raise ValueError("Task Runtime must assign the Task to this Agent before activation")
            elif cause is AgentTransitionCause.TASK_BLOCKED:
                if task_record.task.state is not TaskState.BLOCKED:
                    raise ValueError("Task must be Blocked before its Agent becomes blocked")
                if task_record.task.assigned_agent_id != agent.contract.agent_id:
                    raise ValueError("blocked Task must remain assigned to this Agent")
            elif cause is AgentTransitionCause.TASK_UNBLOCKED:
                if task_record.task.state not in {
                    TaskState.READY, TaskState.QUEUED, TaskState.ASSIGNED, TaskState.RUNNING,
                }:
                    raise ValueError("Task Runtime must unblock the Task before the Agent transition")
                if task_record.task.assigned_agent_id != agent.contract.agent_id:
                    raise ValueError("unblocked Task must remain assigned to this Agent")
            elif cause is AgentTransitionCause.TASK_FINISHED:
                if task_record.task.state not in {
                    TaskState.SUCCEEDED, TaskState.FAILED,
                    TaskState.CANCELLED, TaskState.TIMED_OUT,
                }:
                    raise ValueError("Task Runtime must commit a terminal Task state before Agent deactivation")
            elif cause is AgentTransitionCause.TASK_WAITING:
                if task_record.task.state not in {
                    TaskState.WAITING_EXTERNAL, TaskState.WAITING_USER,
                }:
                    raise ValueError("Task Runtime must commit a waiting Task state before Agent deactivation")
            elif cause is AgentTransitionCause.TASK_DETACHED:
                if task_record.task.assigned_agent_id == agent.contract.agent_id:
                    raise ValueError("Task Runtime must detach or reassign the Task before the Agent transition")
            elif cause is AgentTransitionCause.TASK_REQUEUED:
                if task_record.task.state not in {TaskState.READY, TaskState.QUEUED}:
                    raise ValueError("Task Runtime must requeue the Task before deactivating its Agent")
                if task_record.task.assigned_agent_id != agent.contract.agent_id:
                    raise ValueError("requeued Task must remain assigned to this Agent")
            elif cause is AgentTransitionCause.TASK_LEASE_EXPIRED:
                if event.causation_id is None:
                    raise ValueError("Agent lease-expiry transition requires a causating Task event")
                source_event = self.events.get(self.connection, event.causation_id)
                if (
                    source_event is None
                    or source_event.event_type != "task.lease_expired"
                    or source_event.task_id != task_record.task.contract.task_id
                    or source_event.agent_id != agent.contract.agent_id
                ):
                    raise ValueError("Agent lease-expiry transition requires a matching durable task.lease_expired event")
                if task_record.task.state not in {
                    TaskState.ASSIGNED, TaskState.RUNNING,
                    TaskState.CHECKPOINTING, TaskState.RECOVERING,
                }:
                    raise ValueError("Task must remain in an execution state after lease expiry")
                if task_record.task.assigned_agent_id != agent.contract.agent_id:
                    raise ValueError("expired lease Agent must still own the Task assignment")
                payload = source_event.payload or {}
                lease_id = payload.get("lease_id")
                if not isinstance(lease_id, str) or not lease_id:
                    raise ValueError("lease-expiry event must identify its durable lease")
                lease_row = self.connection.execute(
                    "SELECT task_id, agent_id, status, expires_at FROM task_leases WHERE lease_id = ?",
                    (lease_id,),
                ).fetchone()
                if (
                    lease_row is None
                    or lease_row["task_id"] != str(task_record.task.contract.task_id)
                    or lease_row["agent_id"] != str(agent.contract.agent_id)
                ):
                    raise ValueError("lease-expiry event does not match the assigned Agent and Task")
                lease_expired_at = datetime.fromisoformat(lease_row["expires_at"])
                if lease_row["status"] != "expired" and not (
                    lease_row["status"] == "active"
                    and source_event.timestamp >= lease_expired_at
                ):
                    raise ValueError("Task execution lease has not been durably expired")
        if agent.state is AgentState.TERMINATED:
            active_tasks = self.connection.execute(
                """
                SELECT COUNT(*) AS count FROM tasks
                WHERE assigned_agent_id = ?
                  AND state NOT IN (?, ?, ?, ?)
                """,
                (
                    str(agent.contract.agent_id),
                    TaskState.SUCCEEDED.value,
                    TaskState.FAILED.value,
                    TaskState.CANCELLED.value,
                    TaskState.TIMED_OUT.value,
                ),
            ).fetchone()["count"]
            if active_tasks:
                raise ValueError("Task Runtime must reconcile all non-terminal task ownership before Agent termination")
        record = self._agents.update(
            self.connection,
            agent,
            expected_version=expected_version,
            cause=cause,
            task_id=task_id,
            task_ownership_reconciled=task_ownership_reconciled,
        )
        self._append_event_with_artifact_reference(event)
        self._enqueue_destinations(event.event_id, outbox_destinations)
        return record

    def get_agent(self, agent_id: AgentId) -> AgentRecord | None:
        return self._agents.get(self.connection, agent_id)

    def find_primary_agent(
        self,
        workspace_id: WorkspaceId,
        conversation_id: ConversationId,
    ) -> AgentRecord | None:
        return self._agents.find_primary_for_conversation(
            self.connection, workspace_id, conversation_id,
        )

    def list_agents_for_conversation(
        self,
        workspace_id: WorkspaceId,
        tab_id: TabId,
        conversation_id: ConversationId,
    ) -> tuple[AgentRecord, ...]:
        return self._agents.list_for_conversation(
            self.connection, workspace_id, tab_id, conversation_id,
        )

    def list_agents_for_tab(
        self,
        workspace_id: WorkspaceId,
        tab_id: TabId,
    ) -> tuple[AgentRecord, ...]:
        return self._agents.list_for_tab(
            self.connection, workspace_id, tab_id,
        )

    def append_event(
        self,
        event: DomainEvent,
        *,
        outbox_destinations: tuple[str, ...] = (),
    ) -> None:
        if not isinstance(event, DomainEvent):
            raise TypeError("event must be DomainEvent")
        self._append_event_with_artifact_reference(event)
        self._enqueue_destinations(event.event_id, outbox_destinations)

    def create_task_lease(self, lease):
        return self._task_leases.create(self.connection, lease)

    def get_task_lease(self, lease_id):
        return self._task_leases.get(self.connection, lease_id)

    def get_active_task_lease(self, task_id):
        return self._task_leases.active_for_task(self.connection, task_id)

    def get_latest_task_lease(self, task_id):
        return self._task_leases.latest_for_task(self.connection, task_id)

    def list_due_task_leases(self, *, now: datetime, limit: int):
        return self._task_leases.list_due_active(
            self.connection, now=now, limit=limit,
        )

    def next_task_lease_fencing_token(self, task_id: TaskId) -> int:
        return self._task_leases.next_fencing_token(self.connection, task_id)

    def update_task_lease(self, lease, *, expected_version: int):
        return self._task_leases.update(
            self.connection, lease, expected_version=expected_version,
        )

    def revoke_task_lease(self, task_id: TaskId, *, at: datetime):
        record = self._task_leases.revoke_active_for_task(
            self.connection, task_id, at=at,
        )
        if record is not None:
            self.revoke_resource_leases_for_task(
                task_id, at=at, reason="task_lease_revoked",
            )
        return record

    def validate_task_lease(
        self,
        task: Task,
        lease_id,
        fencing_token: int,
        *,
        now: datetime,
    ):
        return self._task_leases.validate(
            self.connection, task, lease_id, fencing_token, now=now,
        )

    def create_task(
        self,
        task: Task,
        event: DomainEvent,
        *,
        outbox_destinations: tuple[str, ...] = (),
    ) -> TaskRecord:
        self._validate_task_event(task, event)
        existing_records = self._tasks.list_for_workflow(
            self.connection, task.contract.workspace_id, task.workflow_id,
        )
        TaskGraphResolver.resolve(
            (*existing_records, TaskRecord(task=task, version=1)),
            workspace_id=task.contract.workspace_id,
            workflow_id=task.workflow_id,
        )
        record = self._tasks.create(self.connection, task)
        self._append_event_with_artifact_reference(event)
        self._enqueue_destinations(event.event_id, outbox_destinations)
        return record

    def _require_execution_lease(
        self,
        task: Task,
        lease_id: LeaseId | None,
        fencing_token: int | None,
        *,
        lease_now: datetime | None = None,
    ):
        if task.assigned_agent_id is None:
            return None
        if lease_id is None or fencing_token is None:
            raise ValueError("assigned Task execution requires a valid lease ID and fencing token")
        now = lease_now or datetime.now(timezone.utc)
        if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("lease_now must be a timezone-aware datetime")
        now = now.astimezone(timezone.utc)
        if task.contract.deadline is not None and now >= task.contract.deadline:
            raise ValueError("Task deadline has expired")
        return self._task_leases.validate(
            self.connection, task, lease_id, fencing_token, now=now,
        )

    def _revoke_task_lease(
        self,
        task_id: TaskId,
        *,
        at: datetime,
        outbox_destinations: tuple[str, ...] = (),
    ) -> None:
        revoked = self._task_leases.revoke_active_for_task(
            self.connection, task_id, at=at,
        )
        if revoked is None:
            return
        agent = self._agents.get(self.connection, revoked.lease.agent_id)
        if agent is None:
            raise ValueError("cannot revoke lease whose Agent record is missing")
        contract = agent.agent.contract
        event = DomainEvent.now(
            event_type="task.lease_revoked",
            sequence=self.next_task_event_sequence(task_id),
            payload={
                "lease_id": str(revoked.lease.lease_id),
                "fencing_token": revoked.lease.fencing_token,
                "status": revoked.lease.status.value,
            },
            workspace_id=contract.workspace_id,
            tab_id=contract.tab_id,
            conversation_id=contract.conversation_id,
            task_id=task_id,
            agent_id=contract.agent_id,
        )
        self._append_event_with_artifact_reference(event)
        self._enqueue_destinations(event.event_id, outbox_destinations)

    def update_task(
        self,
        task: Task,
        event: DomainEvent,
        *,
        expected_version: int,
        lease_id: LeaseId | None = None,
        fencing_token: int | None = None,
        lease_now: datetime | None = None,
        outbox_destinations: tuple[str, ...] = (),
    ) -> TaskRecord:
        self._validate_task_event(task, event)
        current = self._tasks.get(self.connection, task.contract.task_id)
        if current is None:
            raise KeyError("task does not exist")
        execution_states = {
            TaskState.RUNNING, TaskState.CHECKPOINTING, TaskState.RECOVERING,
        }
        if (
            task.state in execution_states
            and task.assigned_agent_id != current.task.assigned_agent_id
        ):
            raise ValueError("Task must retain its current Agent assignment before entering execution")
        administrative_stop = task.state in {TaskState.CANCELLED, TaskState.TIMED_OUT}
        if current.task.assigned_agent_id is not None and (
            current.task.state in execution_states or task.state in execution_states
        ) and not administrative_stop:
            self._require_execution_lease(
                current.task, lease_id, fencing_token, lease_now=lease_now,
            )
        now = lease_now or datetime.now(timezone.utc)
        record = self._tasks.update(
            self.connection, task, expected_version=expected_version
        )
        self._append_event_with_artifact_reference(event)
        self._enqueue_destinations(event.event_id, outbox_destinations)
        lease_holding_states = {
            TaskState.ASSIGNED, TaskState.RUNNING,
            TaskState.CHECKPOINTING, TaskState.RECOVERING,
        }
        ownership_changed = (
            task.assigned_agent_id != current.task.assigned_agent_id
            or task.attempt_id != current.task.attempt_id
            or task.execution_session_id != current.task.execution_session_id
        )
        if task.state not in lease_holding_states or ownership_changed:
            self._revoke_task_lease(
                task.contract.task_id, at=now,
                outbox_destinations=outbox_destinations,
            )
            self.revoke_resource_leases_for_task(
                task.contract.task_id,
                at=now,
                reason="task_state_or_execution_owner_changed",
                outbox_destinations=outbox_destinations,
            )
        return record

    def update_task_after_expired_lease(
        self,
        task: Task,
        event: DomainEvent,
        *,
        expected_version: int,
        lease_id: LeaseId,
        now: datetime,
        outbox_destinations: tuple[str, ...] = (),
    ) -> TaskRecord:
        """Apply only the two explicit recovery transitions under an expired lease."""
        self._validate_task_event(task, event)
        if not isinstance(lease_id, LeaseId):
            raise TypeError("lease_id must be LeaseId")
        if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("recovery time must be timezone-aware")
        now = now.astimezone(timezone.utc)
        current = self._tasks.get(self.connection, task.contract.task_id)
        if current is None:
            raise KeyError("task does not exist")
        lease_record = self._task_leases.get(self.connection, lease_id)
        if lease_record is None:
            raise ValueError("recovery lease does not exist")
        lease = lease_record.lease
        if lease.status is not LeaseStatus.EXPIRED or now < lease.expires_at:
            raise ValueError("recovery requires a durably expired Task lease")
        if self._task_leases.active_for_task(self.connection, task.contract.task_id) is not None:
            raise ValueError("recovery cannot proceed while another active Task lease exists")
        if (
            current.task.contract.deadline is not None
            and now >= current.task.contract.deadline
        ):
            raise ValueError("Task deadline has expired")
        if (
            lease.task_id != current.task.contract.task_id
            or lease.agent_id != current.task.assigned_agent_id
            or lease.attempt_id != current.task.attempt_id
            or lease.execution_session_id != current.task.execution_session_id
        ):
            raise ValueError("expired lease does not match current Task ownership")
        if (
            task.assigned_agent_id != current.task.assigned_agent_id
            or task.attempt_id != current.task.attempt_id
            or task.execution_session_id != current.task.execution_session_id
        ):
            raise ValueError("recovery transitions must preserve prior ownership until reconciliation")
        execution_states = {
            TaskState.ASSIGNED, TaskState.RUNNING,
            TaskState.CHECKPOINTING, TaskState.RECOVERING,
        }
        if current.task.state not in execution_states:
            raise ValueError("Task is not in a recoverable execution state")
        if current.task.state is TaskState.RECOVERING:
            if task.state is not TaskState.READY:
                raise ValueError("RECOVERING Task may only transition to READY during preparation")
            if event.event_type != "task.state_changed":
                raise ValueError("RECOVERING to READY must append a task.state_changed event")
        else:
            if task.state is not TaskState.RECOVERING:
                raise ValueError("expired execution Task must enter RECOVERING before READY")
            if event.event_type != "task.recovery_started":
                raise ValueError("entering RECOVERING must append a task.recovery_started event")
        record = self._tasks.update(
            self.connection, task, expected_version=expected_version,
        )
        self._append_event_with_artifact_reference(event)
        self._enqueue_destinations(event.event_id, outbox_destinations)
        self.revoke_resource_leases_for_task(
            task.contract.task_id,
            at=now,
            reason="task_recovery_started_or_prepared",
            outbox_destinations=outbox_destinations,
        )
        return record

    def get_task(self, task_id: TaskId) -> TaskRecord | None:
        return self._tasks.get(self.connection, task_id)

    def list_tasks_for_workflow(
        self,
        workspace_id: WorkspaceId,
        workflow_id: WorkflowId | None,
    ) -> tuple[TaskRecord, ...]:
        return self._tasks.list_for_workflow(
            self.connection, workspace_id, workflow_id,
        )

    def list_tasks_for_workspace(
        self,
        workspace_id: WorkspaceId,
    ) -> tuple[TaskRecord, ...]:
        return self._tasks.list_for_workspace(self.connection, workspace_id)

    def save_checkpoint(
        self,
        checkpoint: Checkpoint,
        task: Task,
        event: DomainEvent,
        *,
        expected_version: int,
        lease_id: LeaseId | None = None,
        fencing_token: int | None = None,
        lease_now: datetime | None = None,
        outbox_destinations: tuple[str, ...] = (),
    ) -> TaskRecord:
        self._validate_task_event(task, event)
        current = self._tasks.get(self.connection, task.contract.task_id)
        if current is None:
            raise KeyError("checkpoint task does not exist")
        if current.task.assigned_agent_id is not None:
            self._require_execution_lease(
                current.task, lease_id, fencing_token, lease_now=lease_now,
            )
        if not isinstance(checkpoint, Checkpoint):
            raise TypeError("checkpoint must be Checkpoint")
        if checkpoint.task_id != task.contract.task_id:
            raise ValueError("checkpoint task_id must match task")
        if checkpoint.attempt_id != task.attempt_id:
            raise ValueError("checkpoint attempt_id must match the task's active attempt")
        if task.checkpoint_ref != str(checkpoint.checkpoint_id):
            raise ValueError("task checkpoint_ref must point to the checkpoint being saved")
        if checkpoint.event_sequence is None or checkpoint.event_sequence != event.sequence:
            raise ValueError("checkpoint event_sequence must match its committed checkpoint event")

        self.connection.execute("SAVEPOINT checkpoint_artifact_references")
        try:
            for artifact_uri in checkpoint.artifact_refs:
                self._register_artifact_reference_uri(
                    artifact_uri,
                    owner_type="checkpoint",
                    owner_id=str(checkpoint.checkpoint_id),
                    scope=ScopeRef(ScopeType.TASK, checkpoint.task_id),
                    created_at=checkpoint.created_at,
                )
            self.checkpoints.save(self.connection, checkpoint)
            record = self._tasks.update(
                self.connection, task, expected_version=expected_version
            )
            self._append_event_with_artifact_reference(event)
            self._enqueue_destinations(event.event_id, outbox_destinations)
        except BaseException:
            self.connection.execute("ROLLBACK TO SAVEPOINT checkpoint_artifact_references")
            self.connection.execute("RELEASE SAVEPOINT checkpoint_artifact_references")
            raise
        self.connection.execute("RELEASE SAVEPOINT checkpoint_artifact_references")
        return record

    def get_checkpoint(self, checkpoint_id: CheckpointId) -> Checkpoint | None:
        return self.checkpoints.get(self.connection, checkpoint_id)

    def latest_checkpoint(self, task_id: TaskId) -> Checkpoint | None:
        return self.checkpoints.latest_for_task(self.connection, task_id)

    def prepare_operation(
        self,
        intent: OperationIntent,
        event: DomainEvent,
        *,
        lease_id: LeaseId | None = None,
        fencing_token: int | None = None,
        lease_now: datetime | None = None,
        outbox_destinations: tuple[str, ...] = (),
    ) -> tuple[OperationRecord, bool]:
        if not isinstance(intent, OperationIntent):
            raise TypeError("intent must be OperationIntent")
        if not isinstance(event, DomainEvent):
            raise TypeError("event must be DomainEvent")
        task_record = self._tasks.get(self.connection, intent.task_id)
        if task_record is None:
            raise KeyError("operation task does not exist")
        self._validate_task_event(task_record.task, event)
        if task_record.task.assigned_agent_id is not None:
            self._require_execution_lease(
                task_record.task, lease_id, fencing_token, lease_now=lease_now,
            )

        record, created = self.operations.prepare(
            self.connection, intent, event_sequence=event.sequence
        )
        if not created:
            return record, False
        if task_record.task.attempt_id != intent.attempt_id:
            raise ValueError("new operation attempt_id must match the task's active attempt")
        self._append_event_with_artifact_reference(event)
        self._enqueue_destinations(event.event_id, outbox_destinations)
        return record, True

    def complete_operation(
        self,
        operation_id: OperationId,
        status: OperationStatus,
        event: DomainEvent,
        *,
        result_ref: str | None = None,
        error_code: str | None = None,
        lease_id: LeaseId | None = None,
        fencing_token: int | None = None,
        lease_now: datetime | None = None,
        outbox_destinations: tuple[str, ...] = (),
    ) -> tuple[OperationRecord, bool]:
        current = self.operations.get(self.connection, operation_id)
        if current is None:
            raise KeyError("operation does not exist")
        task_record = self._tasks.get(self.connection, current.task_id)
        if task_record is None:
            raise KeyError("operation task does not exist")
        self._validate_task_event(task_record.task, event)
        if task_record.task.assigned_agent_id is not None:
            self._require_execution_lease(
                task_record.task, lease_id, fencing_token, lease_now=lease_now,
            )

        self.connection.execute("SAVEPOINT operation_artifact_result")
        try:
            record, changed = self.operations.complete(
                self.connection,
                operation_id,
                status,
                result_ref=result_ref,
                error_code=error_code,
                event_sequence=event.sequence,
            )
            if changed and record.result_ref is not None:
                self._register_artifact_reference_uri(
                    record.result_ref,
                    owner_type="operation",
                    owner_id=str(operation_id),
                    scope=ScopeRef(ScopeType.TASK, record.task_id),
                    created_at=record.updated_at,
                )
            if changed:
                self._append_event_with_artifact_reference(event)
                self._enqueue_destinations(event.event_id, outbox_destinations)
        except BaseException:
            self.connection.execute("ROLLBACK TO SAVEPOINT operation_artifact_result")
            self.connection.execute("RELEASE SAVEPOINT operation_artifact_result")
            raise
        self.connection.execute("RELEASE SAVEPOINT operation_artifact_result")
        return record, changed

    def get_operation(self, operation_id: OperationId) -> OperationRecord | None:
        return self.operations.get(self.connection, operation_id)

    def list_task_operations(self, task_id: TaskId) -> tuple[OperationRecord, ...]:
        return self.operations.list_for_task(self.connection, task_id)

    def get_operation_execution_envelope(
        self, operation_id: OperationId,
    ) -> OperationExecutionEnvelope | None:
        if not isinstance(operation_id, OperationId):
            raise TypeError("operation_id must be OperationId")
        operation = self.operations.get(self.connection, operation_id)
        if operation is None:
            return None
        events = self.events.list_tool_operation_prepared(
            self.connection, operation.task_id, str(operation_id),
        )
        if len(events) != 1:
            raise OperationEnvelopeIntegrityError(
                "operation must have exactly one matching tool.operation_prepared event"
            )
        envelope = OperationExecutionEnvelope(operation, events[0])
        task_record = self.get_task(operation.task_id)
        if task_record is None or envelope.prepared_event.workspace_id != task_record.task.contract.workspace_id:
            raise OperationEnvelopeIntegrityError(
                "operation envelope workspace does not match the owning Task"
            )
        return envelope


    def list_unresolved_operations(
        self, *, task_id: TaskId | None = None, limit: int = 100
    ) -> tuple[OperationRecord, ...]:
        return self.operations.list_unresolved(
            self.connection, task_id=task_id, limit=limit
        )
