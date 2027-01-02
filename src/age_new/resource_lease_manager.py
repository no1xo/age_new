"""Shared/exclusive resource lease arbitration with Task-lease fencing."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import math
from typing import Callable, Iterable, Iterator

from age_new.domain.events import DomainEvent
from age_new.domain.ids import (
    AgentId,
    AttemptId,
    ExecutionSessionId,
    LeaseId,
    ResourceId,
    ResourceLeaseId,
    TaskId,
)
from age_new.domain.leases import LeaseStatus
from age_new.domain.resource_leases import (
    ResourceAccessMode,
    ResourceKind,
    ResourceLease,
)
from age_new.persistence.database import SQLiteDatabase
from age_new.persistence.resource_lease_repository import ResourceLeaseRecord


class ResourceLeaseError(RuntimeError):
    """Base shared-resource lease error."""


class ResourceLeaseConflict(ResourceLeaseError):
    """An incompatible shared/exclusive resource lease is already active."""


class StaleResourceLease(ResourceLeaseError):
    """A resource lease or its owning Task lease is stale."""


class CredentialRevoked(ResourceLeaseError):
    """A credential is pending revocation or has been revoked."""


@dataclass(frozen=True, slots=True)
class ResourceLeaseRequest:
    resource_id: ResourceId
    resource_kind: ResourceKind
    access_mode: ResourceAccessMode

    def __post_init__(self) -> None:
        if not isinstance(self.resource_id, ResourceId):
            raise TypeError("resource_id must be ResourceId")
        if not isinstance(self.resource_kind, ResourceKind):
            raise TypeError("resource_kind must be ResourceKind")
        if not isinstance(self.access_mode, ResourceAccessMode):
            raise TypeError("access_mode must be ResourceAccessMode")


class ResourceLeaseManager:
    """Serializes resource arbitration in one transaction and fencing namespace.

    SHARED_READ leases may coexist. EXCLUSIVE leases conflict with every active
    lease for the same workspace/resource. Multi-resource acquisition is sorted
    and all-or-nothing. Every validation is also bound to the owning Task lease.
    """

    def __init__(
        self,
        database: SQLiteDatabase,
        *,
        clock: Callable[[], datetime] | None = None,
        max_ttl_seconds: int = 3600,
        max_resources_per_request: int = 32,
    ) -> None:
        if not callable(getattr(database, "transaction", None)):
            raise TypeError("database must provide transaction()")
        if isinstance(max_ttl_seconds, bool) or not isinstance(max_ttl_seconds, int) or max_ttl_seconds < 1:
            raise ValueError("max_ttl_seconds must be a positive integer")
        if (
            isinstance(max_resources_per_request, bool)
            or not isinstance(max_resources_per_request, int)
            or max_resources_per_request < 1
        ):
            raise ValueError("max_resources_per_request must be a positive integer")
        self.database = database
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.max_ttl_seconds = max_ttl_seconds
        self.max_resources_per_request = max_resources_per_request

    def _now(self) -> datetime:
        value = self.clock()
        if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("resource lease clock must return a timezone-aware datetime")
        return value.astimezone(timezone.utc)

    def _ttl(self, value: int | float) -> timedelta:
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise ValueError("ttl_seconds must be a finite number")
        if value <= 0 or value > self.max_ttl_seconds:
            raise ValueError("ttl_seconds is outside the permitted range")
        return timedelta(seconds=value)

    @staticmethod
    def _event(
        lease: ResourceLease,
        event_type: str,
        sequence: int,
        *,
        reason: str | None = None,
    ) -> DomainEvent:
        payload = {
            "lease_id": str(lease.lease_id),
            "resource_id": str(lease.resource_id),
            "resource_kind": lease.resource_kind.value,
            "access_mode": lease.access_mode.value,
            "fencing_token": lease.fencing_token,
            "status": lease.status.value,
        }
        if reason is not None:
            payload["reason"] = reason
        return DomainEvent.now(
            event_type=event_type,
            sequence=sequence,
            payload=payload,
            workspace_id=lease.workspace_id,
            task_id=lease.task_id,
            agent_id=lease.agent_id,
            execution_session_id=lease.execution_session_id,
        )

    @staticmethod
    def _same_owner(lease: ResourceLease, task_id, agent_id, attempt_id, session_id) -> bool:
        return (
            lease.task_id == task_id
            and lease.agent_id == agent_id
            and lease.attempt_id == attempt_id
            and lease.execution_session_id == session_id
        )

    def _close_stale(
        self,
        unit_of_work,
        record: ResourceLeaseRecord,
        *,
        now: datetime,
        status: LeaseStatus,
        reason: str,
        outbox_destinations: tuple[str, ...],
    ) -> ResourceLeaseRecord:
        closed = record.lease.close(status, at=now)
        updated = unit_of_work.update_resource_lease(
            closed, expected_version=record.version,
        )
        event_type = (
            "resource.lease_expired"
            if status is LeaseStatus.EXPIRED
            else "resource.lease_revoked"
        )
        event = self._event(
            closed,
            event_type,
            unit_of_work.next_task_event_sequence(closed.task_id),
            reason=reason,
        )
        unit_of_work.append_event(event, outbox_destinations=outbox_destinations)
        return updated

    def acquire(
        self,
        task_id: TaskId,
        agent_id: AgentId,
        attempt_id: AttemptId,
        execution_session_id: ExecutionSessionId,
        task_lease_id,
        task_fencing_token: int,
        request: ResourceLeaseRequest,
        *,
        ttl_seconds: int | float = 60,
        outbox_destinations: tuple[str, ...] = (),
    ) -> ResourceLeaseRecord:
        return self.acquire_many(
            task_id,
            agent_id,
            attempt_id,
            execution_session_id,
            task_lease_id,
            task_fencing_token,
            (request,),
            ttl_seconds=ttl_seconds,
            outbox_destinations=outbox_destinations,
        )[0]

    def acquire_many(
        self,
        task_id: TaskId,
        agent_id: AgentId,
        attempt_id: AttemptId,
        execution_session_id: ExecutionSessionId,
        task_lease_id,
        task_fencing_token: int,
        requests: Iterable[ResourceLeaseRequest],
        *,
        ttl_seconds: int | float = 60,
        outbox_destinations: tuple[str, ...] = (),
    ) -> tuple[ResourceLeaseRecord, ...]:
        for name, value, expected in (
            ("task_id", task_id, TaskId),
            ("agent_id", agent_id, AgentId),
            ("attempt_id", attempt_id, AttemptId),
            ("execution_session_id", execution_session_id, ExecutionSessionId),
        ):
            if not isinstance(value, expected):
                raise TypeError(f"{name} must be {expected.__name__}")
        if not isinstance(task_lease_id, LeaseId):
            raise TypeError("task_lease_id must be LeaseId")
        if isinstance(task_fencing_token, bool) or not isinstance(task_fencing_token, int) or task_fencing_token < 1:
            raise ValueError("task_fencing_token must be a positive integer")
        ttl = self._ttl(ttl_seconds)
        normalized = tuple(requests)
        if not normalized or len(normalized) > self.max_resources_per_request:
            raise ValueError("resource request count is outside the permitted range")
        if any(not isinstance(item, ResourceLeaseRequest) for item in normalized):
            raise TypeError("requests must contain ResourceLeaseRequest values")
        resource_ids = [item.resource_id for item in normalized]
        if len(resource_ids) != len(set(resource_ids)):
            raise ValueError("a resource may appear only once in one acquisition request")
        ordered = tuple(sorted(normalized, key=lambda item: item.resource_id.value))

        with self.database.transaction() as unit_of_work:
            now = self._now()
            task_record = unit_of_work.get_task(task_id)
            if task_record is None:
                raise StaleResourceLease("resource owner Task does not exist")
            task = task_record.task
            task_lease = unit_of_work.validate_task_lease(
                task, task_lease_id, task_fencing_token, now=now,
            ).lease
            if (
                task_lease.agent_id != agent_id
                or task_lease.attempt_id != attempt_id
                or task_lease.execution_session_id != execution_session_id
            ):
                raise StaleResourceLease("resource request does not match the Task execution lease")

            results: list[ResourceLeaseRecord] = []
            for request in ordered:
                registered_kind = unit_of_work.resource_kind_for(
                    task.contract.workspace_id, request.resource_id,
                )
                if registered_kind is not None and registered_kind is not request.resource_kind:
                    raise ResourceLeaseConflict(
                        "resource kind cannot change for an existing workspace resource ID"
                    )
                active = unit_of_work.active_resource_leases(
                    task.contract.workspace_id, request.resource_id,
                )
                live: list[ResourceLeaseRecord] = []
                for record in active:
                    lease = record.lease
                    if now >= lease.expires_at:
                        self._close_stale(
                            unit_of_work, record, now=now,
                            status=LeaseStatus.EXPIRED, reason="resource_lease_ttl_elapsed",
                            outbox_destinations=outbox_destinations,
                        )
                        continue
                    owner_task = unit_of_work.get_task(lease.task_id)
                    owner_task_lease = unit_of_work.get_active_task_lease(lease.task_id)
                    owner_is_live = (
                        owner_task is not None
                        and owner_task_lease is not None
                        and now < owner_task_lease.lease.expires_at
                    )
                    if owner_is_live:
                        try:
                            validated_owner_lease = unit_of_work.validate_task_lease(
                                owner_task.task,
                                owner_task_lease.lease.lease_id,
                                owner_task_lease.lease.fencing_token,
                                now=now,
                            ).lease
                            owner_is_live = (
                                validated_owner_lease.agent_id == lease.agent_id
                                and validated_owner_lease.attempt_id == lease.attempt_id
                                and validated_owner_lease.execution_session_id == lease.execution_session_id
                            )
                        except ValueError:
                            owner_is_live = False
                    if not owner_is_live:
                        self._close_stale(
                            unit_of_work, record, now=now,
                            status=LeaseStatus.REVOKED, reason="owning_task_lease_not_valid",
                            outbox_destinations=outbox_destinations,
                        )
                        continue
                    live.append(record)

                if any(record.lease.resource_kind is not request.resource_kind for record in live):
                    raise ResourceLeaseConflict("resource ID is already registered with a different resource kind")
                matching = [
                    record for record in live
                    if self._same_owner(
                        record.lease, task_id, agent_id, attempt_id, execution_session_id,
                    )
                    and record.lease.access_mode is request.access_mode
                ]
                if len(matching) > 1:
                    raise ResourceLeaseConflict("duplicate active resource leases exist for the same owner")
                if matching:
                    results.append(matching[0])
                    continue

                conflicts = [
                    record for record in live
                    if (
                        request.access_mode is ResourceAccessMode.EXCLUSIVE
                        or record.lease.access_mode is ResourceAccessMode.EXCLUSIVE
                    )
                ]
                if conflicts:
                    raise ResourceLeaseConflict(
                        f"resource {request.resource_id} is held by an incompatible lease"
                    )

                lease = ResourceLease(
                    lease_id=ResourceLeaseId.new(),
                    resource_id=request.resource_id,
                    resource_kind=request.resource_kind,
                    workspace_id=task.contract.workspace_id,
                    task_id=task_id,
                    agent_id=agent_id,
                    attempt_id=attempt_id,
                    execution_session_id=execution_session_id,
                    access_mode=request.access_mode,
                    fencing_token=unit_of_work.next_resource_fencing_token(
                        task.contract.workspace_id, request.resource_id,
                    ),
                    status=LeaseStatus.ACTIVE,
                    issued_at=now,
                    heartbeat_at=now,
                    expires_at=now + ttl,
                )
                created = unit_of_work.create_resource_lease(lease)
                event = self._event(
                    lease,
                    "resource.lease_acquired",
                    unit_of_work.next_task_event_sequence(task_id),
                )
                unit_of_work.append_event(
                    event, outbox_destinations=outbox_destinations,
                )
                results.append(created)
            return tuple(results)

    @contextmanager
    def credential_publication_guard(self, credential_ref: str) -> Iterator[None]:
        """Serialize a credential-only side effect against strict revocation."""
        if (
            not isinstance(credential_ref, str)
            or len(credential_ref) != 64
            or any(char not in "0123456789abcdef" for char in credential_ref)
        ):
            raise ValueError("credential_ref must be a lowercase SHA-256 digest")
        with self.database.transaction() as unit_of_work:
            state = unit_of_work.get_credential_revocation_state(credential_ref)
            if state in {"pending", "revoked"}:
                raise CredentialRevoked("credential is not active")
            yield

    @contextmanager
    def publication_guard(
        self,
        lease_id: ResourceLeaseId,
        fencing_token: int,
        task_lease_id: LeaseId,
        task_fencing_token: int,
        *,
        credential_ref: str | None = None,
    ) -> Iterator[None]:
        """Hold the authoritative SQLite write lock across a local publication.

        Every Task/resource lease mutation uses the same BEGIN IMMEDIATE database
        transaction boundary. Keeping this transaction open until the caller's
        publication completes makes lease revocation and publication ordered:
        either revocation commits first and validation fails, or publication
        completes before revocation can commit.
        """
        if not isinstance(lease_id, ResourceLeaseId):
            raise TypeError("lease_id must be ResourceLeaseId")
        if not isinstance(task_lease_id, LeaseId):
            raise TypeError("task_lease_id must be LeaseId")
        if credential_ref is not None:
            if (
                not isinstance(credential_ref, str)
                or len(credential_ref) != 64
                or any(char not in "0123456789abcdef" for char in credential_ref)
            ):
                raise ValueError("credential_ref must be a lowercase SHA-256 digest")
        with self.database.transaction() as unit_of_work:
            # The credential check shares this BEGIN IMMEDIATE lock with revocation.
            if credential_ref is not None:
                state = unit_of_work.get_credential_revocation_state(credential_ref)
                if state in {"pending", "revoked"}:
                    raise CredentialRevoked("credential is not active")
            # Read time only after BEGIN IMMEDIATE has acquired the writer lock.
            now = self._now()
            record = unit_of_work.get_resource_lease(lease_id)
            if record is None:
                raise StaleResourceLease("resource lease does not exist")
            lease = record.lease
            if lease.status is not LeaseStatus.ACTIVE:
                raise StaleResourceLease("resource lease is not active")
            if lease.fencing_token != fencing_token:
                raise StaleResourceLease("resource lease fencing token is stale")
            if now >= lease.expires_at:
                raise StaleResourceLease("resource lease has expired")
            task_record = unit_of_work.get_task(lease.task_id)
            if task_record is None:
                raise StaleResourceLease("resource lease owner Task no longer exists")
            try:
                task_lease = unit_of_work.validate_task_lease(
                    task_record.task, task_lease_id, task_fencing_token, now=now,
                ).lease
            except ValueError as error:
                raise StaleResourceLease("owning Task execution lease is no longer valid") from error
            if lease.workspace_id != task_record.task.contract.workspace_id:
                raise StaleResourceLease("resource and Task workspace scopes differ")
            if not self._same_owner(
                lease, task_record.task.contract.task_id, task_lease.agent_id,
                task_lease.attempt_id, task_lease.execution_session_id,
            ):
                raise StaleResourceLease("resource and Task lease ownership identities differ")
            yield

    def validate(
        self,
        lease_id: ResourceLeaseId,
        fencing_token: int,
        task_lease_id,
        task_fencing_token: int,
    ) -> ResourceLeaseRecord:
        if not isinstance(lease_id, ResourceLeaseId):
            raise TypeError("lease_id must be ResourceLeaseId")
        if not isinstance(task_lease_id, LeaseId):
            raise TypeError("task_lease_id must be LeaseId")
        with self.database.transaction() as unit_of_work:
            now = self._now()
            record = unit_of_work.get_resource_lease(lease_id)
            if record is None:
                raise StaleResourceLease("resource lease does not exist")
            lease = record.lease
            if lease.status is not LeaseStatus.ACTIVE:
                raise StaleResourceLease("resource lease is not active")
            if lease.fencing_token != fencing_token:
                raise StaleResourceLease("resource lease fencing token is stale")
            if now >= lease.expires_at:
                raise StaleResourceLease("resource lease has expired")
            task_record = unit_of_work.get_task(lease.task_id)
            if task_record is None:
                raise StaleResourceLease("resource lease owner Task no longer exists")
            try:
                task_lease = unit_of_work.validate_task_lease(
                    task_record.task, task_lease_id, task_fencing_token, now=now,
                ).lease
            except ValueError as error:
                raise StaleResourceLease("owning Task execution lease is no longer valid") from error
            if lease.workspace_id != task_record.task.contract.workspace_id:
                raise StaleResourceLease("resource and Task workspace scopes differ")
            if not self._same_owner(
                lease, task_record.task.contract.task_id, task_lease.agent_id,
                task_lease.attempt_id, task_lease.execution_session_id,
            ):
                raise StaleResourceLease("resource and Task lease ownership identities differ")
            return record

    def heartbeat(
        self,
        lease_id: ResourceLeaseId,
        fencing_token: int,
        task_lease_id,
        task_fencing_token: int,
        *,
        ttl_seconds: int | float = 60,
    ) -> ResourceLeaseRecord:
        ttl = self._ttl(ttl_seconds)
        from age_new.domain.ids import LeaseId
        if not isinstance(lease_id, ResourceLeaseId):
            raise TypeError("lease_id must be ResourceLeaseId")
        if not isinstance(task_lease_id, LeaseId):
            raise TypeError("task_lease_id must be LeaseId")
        with self.database.transaction() as unit_of_work:
            now = self._now()
            latest = unit_of_work.get_resource_lease(lease_id)
            if latest is None:
                raise StaleResourceLease("resource lease does not exist")
            if latest.lease.status is not LeaseStatus.ACTIVE:
                raise StaleResourceLease("resource lease is not active")
            if latest.lease.fencing_token != fencing_token:
                raise StaleResourceLease("resource lease fencing token is stale")
            if now >= latest.lease.expires_at:
                raise StaleResourceLease("resource lease has expired")
            task_record = unit_of_work.get_task(latest.lease.task_id)
            if task_record is None:
                raise StaleResourceLease("resource lease owner Task no longer exists")
            try:
                task_lease = unit_of_work.validate_task_lease(
                    task_record.task, task_lease_id, task_fencing_token, now=now,
                ).lease
            except ValueError as error:
                raise StaleResourceLease("owning Task execution lease is no longer valid") from error
            if latest.lease.workspace_id != task_record.task.contract.workspace_id:
                raise StaleResourceLease("resource and Task workspace scopes differ")
            if not self._same_owner(
                latest.lease, task_record.task.contract.task_id, task_lease.agent_id,
                task_lease.attempt_id, task_lease.execution_session_id,
            ):
                raise StaleResourceLease("resource and Task lease ownership identities differ")
            renewed = latest.lease.heartbeat(at=now, expires_at=now + ttl)
            return unit_of_work.update_resource_lease(
                renewed, expected_version=latest.version,
            )

    def release(
        self,
        lease_id: ResourceLeaseId,
        fencing_token: int,
        *,
        outbox_destinations: tuple[str, ...] = (),
    ) -> ResourceLeaseRecord:
        with self.database.transaction() as unit_of_work:
            now = self._now()
            current = unit_of_work.get_resource_lease(lease_id)
            if current is None:
                raise StaleResourceLease("resource lease does not exist")
            if current.lease.fencing_token != fencing_token:
                raise StaleResourceLease("resource lease fencing token is stale")
            if current.lease.status is not LeaseStatus.ACTIVE:
                return current
            status = LeaseStatus.EXPIRED if now >= current.lease.expires_at else LeaseStatus.RELEASED
            closed = current.lease.close(status, at=now)
            updated = unit_of_work.update_resource_lease(
                closed, expected_version=current.version,
            )
            event = self._event(
                closed,
                "resource.lease_expired" if status is LeaseStatus.EXPIRED else "resource.lease_released",
                unit_of_work.next_task_event_sequence(closed.task_id),
            )
            unit_of_work.append_event(
                event, outbox_destinations=outbox_destinations,
            )
            return updated

    def expire_due(
        self,
        *,
        limit: int = 100,
        outbox_destinations: tuple[str, ...] = (),
    ) -> tuple[ResourceLeaseRecord, ...]:
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1000:
            raise ValueError("limit must be an integer between 1 and 1000")
        expired: list[ResourceLeaseRecord] = []
        with self.database.transaction() as unit_of_work:
            now = self._now()
            for current in unit_of_work.due_resource_leases(now=now, limit=limit):
                closed = current.lease.close(LeaseStatus.EXPIRED, at=now)
                updated = unit_of_work.update_resource_lease(
                    closed, expected_version=current.version,
                )
                event = self._event(
                    closed,
                    "resource.lease_expired",
                    unit_of_work.next_task_event_sequence(closed.task_id),
                )
                unit_of_work.append_event(
                    event, outbox_destinations=outbox_destinations,
                )
                expired.append(updated)
        return tuple(expired)
