"""Application configuration, dependency composition, and process lifecycle."""
from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from dataclasses import dataclass, field
import math
import os
from pathlib import Path
import threading
import time
from typing import Any, Callable
from uuid import uuid4

from age_new.agent_runtime import AgentRuntime
from age_new.domain.ids import LeaseId, WorkspaceId
from age_new.domain.tasks import TaskAdmissionEvidence
from age_new.fair_scheduler import FairTaskScheduler
from age_new.persistence import OutboxDispatcher, SQLiteDatabase, TombstoneJournal
from age_new.task_admission import TaskAdmissionCoordinator, TaskAdmissionGate
from age_new.task_assignment import TaskAssignmentService
from age_new.task_cancellation import TaskCancellationRegistry
from age_new.task_execution import TaskExecutionService
from age_new.task_leases import TaskLeaseManager
from age_new.task_supervisor import TaskSupervisor, TaskSupervisorTransport
from age_new.tool_executor import ToolExecutor


@dataclass(frozen=True, slots=True)
class CoreRuntimeConfig:
    """Validated process configuration; credentials are excluded from repr."""

    database_path: Path
    tombstone_journal_path: Path
    extension_id: str
    pairing_token: str = field(repr=False)
    workspace_id: str
    browser_bridge_port: int = 8766
    task_queue_max_size: int = 1000
    task_queue_aging_interval_seconds: float = 30.0
    task_lease_ttl_seconds: int = 60

    def __post_init__(self) -> None:
        if isinstance(self.task_queue_max_size, bool) or not isinstance(self.task_queue_max_size, int) or self.task_queue_max_size < 1:
            raise ValueError("task_queue_max_size must be a positive integer")
        if (
            isinstance(self.task_queue_aging_interval_seconds, bool)
            or not isinstance(self.task_queue_aging_interval_seconds, (int, float))
            or not math.isfinite(self.task_queue_aging_interval_seconds)
            or self.task_queue_aging_interval_seconds <= 0
        ):
            raise ValueError("task_queue_aging_interval_seconds must be finite and positive")
        if isinstance(self.task_lease_ttl_seconds, bool) or not isinstance(self.task_lease_ttl_seconds, int) or not 1 <= self.task_lease_ttl_seconds <= 3600:
            raise ValueError("task_lease_ttl_seconds must be an integer between 1 and 3600")

    @classmethod
    def from_environment(
        cls, environ: Mapping[str, str] | None = None,
    ) -> "CoreRuntimeConfig":
        values = os.environ if environ is None else environ
        required = {
            "AGE_NEW_DB_PATH": values.get("AGE_NEW_DB_PATH"),
            "AGE_NEW_TOMBSTONE_JOURNAL_PATH": values.get("AGE_NEW_TOMBSTONE_JOURNAL_PATH"),
            "AGE_NEW_EXTENSION_ID": values.get("AGE_NEW_EXTENSION_ID"),
            "AGE_NEW_BROWSER_BRIDGE_TOKEN": values.get("AGE_NEW_BROWSER_BRIDGE_TOKEN"),
            "AGE_NEW_WORKSPACE_ID": values.get("AGE_NEW_WORKSPACE_ID"),
        }
        if any(not value for value in required.values()):
            raise SystemExit(
                "AGE_NEW_DB_PATH, AGE_NEW_TOMBSTONE_JOURNAL_PATH, AGE_NEW_EXTENSION_ID, "
                "AGE_NEW_BROWSER_BRIDGE_TOKEN, and AGE_NEW_WORKSPACE_ID must be configured"
            )
        try:
            port = int(values.get("AGE_NEW_BROWSER_BRIDGE_PORT", "8766"))
        except ValueError as error:
            raise SystemExit("AGE_NEW_BROWSER_BRIDGE_PORT must be an integer") from error
        try:
            queue_max_size = int(values.get("AGE_NEW_TASK_QUEUE_MAX_SIZE", "1000"))
            queue_aging_interval = float(values.get("AGE_NEW_TASK_QUEUE_AGING_INTERVAL_SECONDS", "30"))
            task_lease_ttl = int(values.get("AGE_NEW_TASK_LEASE_TTL_SECONDS", "60"))
        except ValueError as error:
            raise SystemExit("Task queue limits and Task lease TTL must be numeric") from error
        if not 0 <= port <= 65535:
            raise SystemExit("AGE_NEW_BROWSER_BRIDGE_PORT must be between 0 and 65535")
        try:
            return cls(
                database_path=Path(required["AGE_NEW_DB_PATH"]),
                tombstone_journal_path=Path(required["AGE_NEW_TOMBSTONE_JOURNAL_PATH"]),
                extension_id=required["AGE_NEW_EXTENSION_ID"],
                pairing_token=required["AGE_NEW_BROWSER_BRIDGE_TOKEN"],
                workspace_id=required["AGE_NEW_WORKSPACE_ID"],
                browser_bridge_port=port,
                task_queue_max_size=queue_max_size,
                task_queue_aging_interval_seconds=queue_aging_interval,
                task_lease_ttl_seconds=task_lease_ttl,
            )
        except ValueError as error:
            raise SystemExit(f"Invalid Core Runtime configuration: {error}") from error


@dataclass(frozen=True, slots=True)
class CoreRuntimeServices:
    """Shared application services composed over one initialized database."""

    agent_runtime: AgentRuntime
    task_assignment: TaskAssignmentService
    task_supervisor: TaskSupervisor
    supervisor_transport: TaskSupervisorTransport
    task_lease_manager: TaskLeaseManager
    task_cancellation_registry: TaskCancellationRegistry
    task_execution: TaskExecutionService | None
    task_scheduler: FairTaskScheduler
    task_admission: TaskAdmissionCoordinator | None
    outbox_dispatcher: OutboxDispatcher


def _compose_runtime_services(
    database: SQLiteDatabase,
    *,
    task_queue_max_size: int,
    task_queue_aging_interval_seconds: float,
    task_lease_ttl_seconds: int,
    task_admission_gate: TaskAdmissionGate | None = None,
    tool_executor_factory: Callable[[SQLiteDatabase, TaskLeaseManager], ToolExecutor] | None = None,
) -> CoreRuntimeServices:
    """Wire canonical services; admission and execution require explicit host adapters."""
    cancellation_registry = TaskCancellationRegistry()
    supervisor = TaskSupervisor(database, cancellation_registry=cancellation_registry)
    task_lease_manager = TaskLeaseManager(database)
    task_assignment = TaskAssignmentService(database)
    scheduler = FairTaskScheduler(
        max_queue_size=task_queue_max_size,
        aging_interval_seconds=task_queue_aging_interval_seconds,
        clock=time.monotonic,
    )
    task_admission = None
    if task_admission_gate is not None:
        task_admission = TaskAdmissionCoordinator(
            database,
            scheduler,
            task_assignment,
            task_admission_gate,
            lease_ttl_seconds=task_lease_ttl_seconds,
        )
    supervisor_transport = TaskSupervisorTransport(
        supervisor,
        decision_handler=(
            task_admission.enqueue_supervisor_decision
            if task_admission is not None else None
        ),
    )
    outbox_dispatcher = OutboxDispatcher(
        database,
        supervisor_transport,
        worker_id=f"core-runtime-{uuid4().hex}",
        destinations=(TaskSupervisorTransport.DESTINATION,),
    )
    task_execution = None
    if tool_executor_factory is not None:
        tool_executor = tool_executor_factory(database, task_lease_manager)
        if getattr(tool_executor, "database", None) is not database:
            raise ValueError("ToolExecutor factory must bind the Core Runtime database")
        if getattr(tool_executor, "task_lease_manager", None) is not task_lease_manager:
            raise ValueError("ToolExecutor factory must reuse the Core Runtime TaskLeaseManager")
        task_execution = TaskExecutionService(
            database, task_lease_manager, tool_executor,
            cancellation_registry=cancellation_registry,
        )
    return CoreRuntimeServices(
        agent_runtime=AgentRuntime(database),
        task_assignment=task_assignment,
        task_supervisor=supervisor,
        supervisor_transport=supervisor_transport,
        task_lease_manager=task_lease_manager,
        task_cancellation_registry=cancellation_registry,
        task_execution=task_execution,
        task_scheduler=scheduler,
        task_admission=task_admission,
        outbox_dispatcher=outbox_dispatcher,
    )


def _recover_context_graph(database: SQLiteDatabase) -> None:
    """Complete Event Store-derived graph recovery before opening the listener."""
    from age_new.browser_ingress import _recover_context_graph_before_serving

    _recover_context_graph_before_serving(database)


def _create_browser_ingress_server(
    database: SQLiteDatabase, *, extension_id: str, pairing_token: str,
    workspace_id: WorkspaceId, port: int,
    health_provider: Callable[[], Mapping[str, str]],
    runtime_services: CoreRuntimeServices,
):
    """Compose the current HTTP adapter without making it a runtime dependency."""
    from age_new.browser_ingress import create_browser_ingress_server

    return create_browser_ingress_server(
        database,
        extension_id=extension_id,
        pairing_token=pairing_token,
        workspace_id=workspace_id,
        port=port,
        health_provider=health_provider,
        agent_runtime=runtime_services.agent_runtime,
    )


class CoreRuntime:
    """Owns startup ordering, dependency wiring, serving, and shutdown."""

    def __init__(
        self,
        config: CoreRuntimeConfig,
        *,
        database_factory: Callable[..., SQLiteDatabase] | None = None,
        journal_factory: Callable[..., TombstoneJournal] | None = None,
        recovery: Callable[[SQLiteDatabase], None] | None = None,
        server_factory: Callable[..., Any] | None = None,
        tool_executor_factory: Callable[[SQLiteDatabase, TaskLeaseManager], ToolExecutor] | None = None,
        task_admission_gate: TaskAdmissionGate | None = None,
    ) -> None:
        self.config = config
        self._database_factory = database_factory or SQLiteDatabase
        self._journal_factory = journal_factory or TombstoneJournal
        self._recovery = recovery or _recover_context_graph
        self._server_factory = server_factory or _create_browser_ingress_server
        if tool_executor_factory is not None and not callable(tool_executor_factory):
            raise TypeError("tool_executor_factory must be callable")
        if task_admission_gate is not None and (
            not callable(getattr(task_admission_gate, "evaluate", None))
            or not callable(getattr(task_admission_gate, "release", None))
        ):
            raise TypeError("task_admission_gate must provide evaluate() and release()")
        self._tool_executor_factory = tool_executor_factory
        self._task_admission_gate = task_admission_gate
        self._server: Any | None = None
        self._services: CoreRuntimeServices | None = None
        self._state = "stopped"
        self._state_lock = threading.Lock()

    @classmethod
    def from_environment(
        cls, environ: Mapping[str, str] | None = None,
    ) -> "CoreRuntime":
        return cls(CoreRuntimeConfig.from_environment(environ))

    @property
    def services(self) -> CoreRuntimeServices:
        """Return composed services only while the application is running."""
        with self._state_lock:
            if self._state != "ready" or self._services is None:
                raise RuntimeError("Core Runtime services are unavailable before readiness or after shutdown")
            return self._services

    def health(self) -> dict[str, str]:
        """Return lifecycle readiness only; this is not a dependency health probe."""
        with self._state_lock:
            return {"status": self._state}

    def start(self):
        """Initialize durable state and recover projections before binding HTTP."""
        with self._state_lock:
            if self._server is not None or self._state in {"starting", "stopping"}:
                raise RuntimeError("Core Runtime is already started or changing state")
            self._state = "starting"
        try:
            journal = self._journal_factory(self.config.tombstone_journal_path)
            database = self._database_factory(
                self.config.database_path, tombstone_journal=journal,
            )
            # Journal replay is part of initialize(); graph recovery must follow it.
            # A missing journal is never auto-created during ordinary service startup.
            database.initialize()
            self._recovery(database)
            services = _compose_runtime_services(
                database,
                task_queue_max_size=self.config.task_queue_max_size,
                task_queue_aging_interval_seconds=self.config.task_queue_aging_interval_seconds,
                task_lease_ttl_seconds=self.config.task_lease_ttl_seconds,
                task_admission_gate=self._task_admission_gate,
                tool_executor_factory=self._tool_executor_factory,
            )
            if services.task_admission is not None:
                services.task_admission.refresh_workspace_ready_tasks(
                    WorkspaceId(self.config.workspace_id),
                )
            server = self._server_factory(
                database,
                extension_id=self.config.extension_id,
                pairing_token=self.config.pairing_token,
                workspace_id=WorkspaceId(self.config.workspace_id),
                port=self.config.browser_bridge_port,
                health_provider=self.health,
                runtime_services=services,
            )
            with self._state_lock:
                self._server = server
                self._services = services
                self._state = "ready"
            return server
        except BaseException:
            with self._state_lock:
                self._services = None
                self._state = "failed"
            raise

    def dispatch_once(self, *, limit: int = 100):
        """Deliver one bounded batch of durable Outbox events."""
        return self.services.outbox_dispatcher.dispatch_once(limit=limit)

    def admit_once(self):
        """Admit at most one READY Task when an explicit trusted gate is configured."""
        admission = self.services.task_admission
        if admission is None:
            raise RuntimeError("Task admission requires an explicitly configured Policy/Resource gate")
        return admission.admit_next()

    def release_admission_reservation(self, evidence: TaskAdmissionEvidence) -> None:
        """Release a successful admission reservation after Task lifecycle completion."""
        admission = self.services.task_admission
        if admission is None:
            raise RuntimeError("Task admission is not configured")
        admission.release_reservation(evidence)

    def renew_admission_reservation(self, evidence: TaskAdmissionEvidence, *, expires_at):
        """Explicitly renew an active admission reservation; caller also heartbeats Task lease."""
        admission = self.services.task_admission
        if admission is None:
            raise RuntimeError("Task admission is not configured")
        return admission.renew_reservation(evidence, expires_at=expires_at)

    def heartbeat_task_and_renew_admission(
        self,
        lease_id: LeaseId,
        fencing_token: int,
        evidence: TaskAdmissionEvidence,
        *,
        task_lease_ttl_seconds: int | float,
        admission_expires_at: datetime,
    ):
        """Explicitly heartbeat the owning Task lease before renewing its admission reservation.

        The Task lease is renewed first so a failed/ambiguous external admission renewal
        cannot leave a longer-lived admission reservation backed by an expired lease.
        This is a synchronous host-invoked operation, not a background heartbeat loop.
        A successful Task heartbeat may remain extended if admission renewal then fails.
        """
        if not isinstance(lease_id, LeaseId):
            raise TypeError("lease_id must be LeaseId")
        if not isinstance(evidence, TaskAdmissionEvidence):
            raise TypeError("evidence must be TaskAdmissionEvidence")
        if not isinstance(admission_expires_at, datetime) or admission_expires_at.tzinfo is None or admission_expires_at.utcoffset() is None:
            raise ValueError("admission_expires_at must be timezone-aware")
        admission = self.services.task_admission
        if admission is None:
            raise RuntimeError("Task admission is not configured")
        leases = self.services.task_lease_manager
        current = leases.validate(lease_id, fencing_token)
        if current.lease.task_id != evidence.task_id:
            raise ValueError("Task lease does not own the admission evidence Task")
        renewed_lease = leases.heartbeat(
            lease_id, fencing_token, ttl_seconds=task_lease_ttl_seconds,
        )
        target_expiry = admission_expires_at.astimezone(renewed_lease.lease.expires_at.tzinfo)
        if target_expiry > renewed_lease.lease.expires_at:
            raise ValueError("admission reservation expiry cannot exceed renewed Task lease expiry")
        renewed_admission = admission.renew_reservation(
            evidence, expires_at=admission_expires_at,
        )
        return renewed_lease, renewed_admission

    def close(self) -> None:
        """Close the listener once; durable stores use per-transaction connections."""
        with self._state_lock:
            if self._state == "starting":
                raise RuntimeError("Core Runtime cannot close while startup is in progress")
            server, self._server = self._server, None
            self._services = None
            if server is None:
                if self._state != "failed":
                    self._state = "stopped"
                return
            self._state = "stopping"
        try:
            server.server_close()
        finally:
            with self._state_lock:
                self._state = "stopped"

    def serve_forever(self) -> None:
        """Run the composed service and always close the listener on exit."""
        server = self.start()
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            self.close()


def main() -> None:
    """Load process configuration and run the application lifecycle."""
    CoreRuntime.from_environment().serve_forever()


if __name__ == "__main__":
    main()
