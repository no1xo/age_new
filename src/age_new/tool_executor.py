"""Policy-bound execution of model-proposed tools.

Only trusted, startup-registered providers are callable. Model output supplies a
proposal, never principal, lease, resource, approval, or policy authority.
"""
from __future__ import annotations

from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import io
import json
import sys
from types import MappingProxyType
from typing import Callable, Mapping

from age_new.artifacts import ArtifactRef
from age_new.domain.events import DomainEvent
from age_new.domain.ids import ArtifactReferenceId, LeaseId, OperationId, ResourceLeaseId
from age_new.domain.graph import ScopeRef, ScopeType
from age_new.domain.resource_leases import ResourceAccessMode
from age_new.domain.tasks import TaskState
from age_new.model_registry import ToolCallProposal, ToolCallResult
from age_new.persistence.artifact_catalog import ArtifactObjectState
from age_new.persistence.database import SQLiteDatabase
from age_new.persistence.operation_journal import (
    IdempotencyConflict,
    OperationIntent,
    OperationRecord,
    OperationStatus,
)
from age_new.policy_runtime import (
    PolicyActionRequest,
    PolicyDecision,
    PolicyPrincipal,
    PolicyRuntime,
)
from age_new.resource_lease_manager import CredentialRevoked, ResourceLeaseManager
from age_new.task_leases import TaskLeaseManager
from age_new.tool_artifacts import ToolResultWithArtifacts
from age_new.tool_registry import ToolRegistrySnapshot


class ToolExecutionError(RuntimeError):
    """A tool call failed or could not be safely finalized."""

    def __init__(
        self,
        operation_id: OperationId,
        status: OperationStatus,
        error_code: str | None = None,
    ) -> None:
        self.operation_id = operation_id
        self.status = status
        self.error_code = error_code
        super().__init__(f"tool operation {operation_id} ended in state {status.value}")


class ToolOperationNotReplayable(ToolExecutionError):
    """An idempotent delivery found an operation that must be reconciled, not replayed."""


class ToolExecutionNotDispatched(RuntimeError):
    """Provider evidence proves that no external side effect crossed dispatch."""

    def __init__(self, error_code: str) -> None:
        if (
            not isinstance(error_code, str) or not error_code
            or len(error_code) > 64 or not error_code.isascii()
            or not error_code.isidentifier() or error_code != error_code.lower()
        ):
            raise ValueError("error_code must be a lowercase machine-readable identifier")
        super().__init__(error_code)
        self.error_code = error_code


class ToolExecutionOutcomeUnknown(RuntimeError):
    """Provider cannot establish whether an external side effect completed."""

    def __init__(self, error_code: str) -> None:
        if (
            not isinstance(error_code, str) or not error_code
            or len(error_code) > 64 or not error_code.isascii()
            or not error_code.isidentifier() or error_code != error_code.lower()
        ):
            raise ValueError("error_code must be a lowercase machine-readable identifier")
        super().__init__(error_code)
        self.error_code = error_code


@dataclass(frozen=True, slots=True)
class ToolExecutionContext:
    """Trusted server-side authority supplied by the Task execution runtime."""

    principal: PolicyPrincipal
    task_lease_id: LeaseId
    task_fencing_token: int
    resource_lease_id: ResourceLeaseId | None = None
    resource_fencing_token: int | None = None
    approval_reference: str | None = None
    tab_id: str | None = None
    origin: str | None = None
    observation_id: str | None = None
    observation_version: int | None = None
    observed_at: datetime | None = None
    cancellation_check: Callable[[], bool] = lambda: False

    def __post_init__(self) -> None:
        if not isinstance(self.principal, PolicyPrincipal):
            raise TypeError("principal must be a trusted PolicyPrincipal")
        if not isinstance(self.task_lease_id, LeaseId):
            raise TypeError("task_lease_id must be LeaseId")
        if isinstance(self.task_fencing_token, bool) or not isinstance(self.task_fencing_token, int) or self.task_fencing_token < 1:
            raise ValueError("task_fencing_token must be a positive integer")
        if (self.resource_lease_id is None) != (self.resource_fencing_token is None):
            raise ValueError("resource lease ID and fencing token must be supplied together")
        if self.resource_lease_id is not None and not isinstance(self.resource_lease_id, ResourceLeaseId):
            raise TypeError("resource_lease_id must be ResourceLeaseId")
        if self.resource_fencing_token is not None and (
            isinstance(self.resource_fencing_token, bool)
            or not isinstance(self.resource_fencing_token, int)
            or self.resource_fencing_token < 1
        ):
            raise ValueError("resource_fencing_token must be a positive integer")
        if self.observation_version is not None and (
            isinstance(self.observation_version, bool)
            or not isinstance(self.observation_version, int)
            or self.observation_version < 1
        ):
            raise ValueError("observation_version must be a positive integer")
        if self.observed_at is not None and (
            self.observed_at.tzinfo is None or self.observed_at.utcoffset() is None
        ):
            raise ValueError("observed_at must be timezone-aware")
        if not callable(self.cancellation_check):
            raise TypeError("cancellation_check must be callable")


@dataclass(frozen=True, slots=True)
class ToolInvocation:
    call_id: str
    tool_name: str
    tool_version: str
    provider_ref: str
    provider_version: str
    arguments: Mapping[str, object]
    arguments_sha256: str
    operation_id: OperationId
    task_id: str
    agent_id: str
    resource_id: str | None
    deadline_at: datetime
    is_cancelled: Callable[[], bool]
    execution_session_id: str | None = None
    tab_id: str | None = None
    origin: str | None = None
    observation_id: str | None = None
    observation_version: int | None = None
    observed_at: datetime | None = None
    task_lease_id: LeaseId | None = None
    task_fencing_token: int | None = None
    resource_lease_id: ResourceLeaseId | None = None
    resource_fencing_token: int | None = None
    policy_decision_id: str | None = None
    idempotency_key: str | None = None
    approval_reference: str | None = None


@dataclass(frozen=True, slots=True)
class ToolExecutionResult:
    call_id: str
    operation_id: OperationId
    status: OperationStatus
    result: object
    artifact: ArtifactRef
    result_ref: str
    replayed: bool = False

    def as_model_result(self, tool_name: str) -> ToolCallResult:
        if self.status is not OperationStatus.SUCCEEDED:
            raise ValueError("only a completed successful tool result can be returned to the model")
        output_json = json.dumps(
            {"result": self.result, "result_ref": self.result_ref},
            sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False,
        )
        return ToolCallResult(self.call_id, tool_name, output_json, self.result_ref)


class ToolExecutor:
    """Executes one proposal through PolicyRuntime, durable leases and OperationJournal.

    Provider adapters are trusted code and must call the supplied policy callback
    and enter the supplied resource guard around every external side effect.
    """

    def __init__(
        self,
        snapshot: ToolRegistrySnapshot,
        policy_runtime: PolicyRuntime,
        task_lease_manager: TaskLeaseManager,
        resource_lease_manager: ResourceLeaseManager,
        database: SQLiteDatabase,
        artifact_storage,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        if not isinstance(snapshot, ToolRegistrySnapshot):
            raise TypeError("snapshot must be ToolRegistrySnapshot")
        if not isinstance(policy_runtime, PolicyRuntime):
            raise TypeError("policy_runtime must be PolicyRuntime")
        if task_lease_manager.database is not database:
            raise ValueError("Task lease manager and executor must share one database")
        if resource_lease_manager.database is not database:
            raise ValueError("resource lease manager and executor must share one database")
        if not callable(getattr(artifact_storage, "put", None)) or not callable(
            getattr(artifact_storage, "open_verified", None)
        ):
            raise TypeError("artifact_storage must provide put() and open_verified()")
        if not callable(clock):
            raise TypeError("clock must be callable")
        self.snapshot = snapshot
        self.policy_runtime = policy_runtime
        self.task_lease_manager = task_lease_manager
        self.resource_lease_manager = resource_lease_manager
        self.database = database
        self.artifact_storage = artifact_storage
        self.clock = clock

    def execute(
        self,
        proposal: ToolCallProposal,
        context: ToolExecutionContext,
        *,
        idempotency_key: str,
    ) -> ToolExecutionResult:
        if not isinstance(proposal, ToolCallProposal):
            raise TypeError("proposal must be ToolCallProposal")
        if not isinstance(context, ToolExecutionContext):
            raise TypeError("context must be ToolExecutionContext")

        registration = self.snapshot.resolve_tool(proposal.name)
        arguments = self.snapshot.validate_arguments(proposal)
        canonical_arguments = self.snapshot.canonical_arguments_json(proposal)
        arguments_digest = sha256(canonical_arguments.encode("utf-8")).hexdigest()
        resource_id = self.snapshot.resource_id_for(proposal)
        provider = self.snapshot.resolve_tool_provider(proposal.name)

        task_record = self.task_lease_manager.validate(
            context.task_lease_id, context.task_fencing_token,
        )
        task_lease = task_record.lease
        with self.database.transaction() as unit:
            durable_task = unit.get_task(task_lease.task_id)
            if durable_task is None:
                raise KeyError("leased Task no longer exists")
            task = durable_task.task
            workspace_id = task.contract.workspace_id
            if (
                task.attempt_id != task_lease.attempt_id
                or task.assigned_agent_id != task_lease.agent_id
                or task_lease.task_id != task.contract.task_id
            ):
                raise PermissionError("Task lease does not own the active Task attempt")
            if task.state is not TaskState.RUNNING:
                raise PermissionError("tools may execute only for a running Task")
            if registration.capability not in task.contract.permissions:
                raise PermissionError("tool capability is not declared by the Task contract")
            if str(workspace_id) != context.principal.workspace_id:
                raise PermissionError("trusted principal and Task workspace differ")

        resource_record = None
        if registration.resource_scope_required:
            if context.resource_lease_id is None:
                raise PermissionError("tool requires a current resource lease")
            resource_record = self.resource_lease_manager.validate(
                context.resource_lease_id,
                context.resource_fencing_token,
                context.task_lease_id,
                context.task_fencing_token,
            )
            resource_lease = resource_record.lease
            expected_mode = (
                ResourceAccessMode.EXCLUSIVE
                if registration.side_effect else ResourceAccessMode.SHARED_READ
            )
            if (
                resource_id is None
                or resource_lease.resource_id != resource_id
                or resource_lease.resource_kind is not registration.resource_kind
                or resource_lease.workspace_id != workspace_id
                or resource_lease.task_id != task_lease.task_id
                or resource_lease.agent_id != task_lease.agent_id
                or resource_lease.attempt_id != task_lease.attempt_id
                or resource_lease.execution_session_id != task_lease.execution_session_id
                or resource_lease.access_mode is not expected_mode
            ):
                raise PermissionError("resource lease does not exactly match the registered tool scope")
        elif context.resource_lease_id is not None or registration.side_effect:
            raise PermissionError("unscoped tools cannot receive resource leases or perform side effects")

        policy_request = PolicyActionRequest(
            principal_id=context.principal.principal_id,
            workspace_id=str(workspace_id),
            task_id=str(task_lease.task_id),
            agent_id=str(task_lease.agent_id),
            capability=registration.capability,
            action=registration.action,
            arguments_sha256=arguments_digest,
            resource_scope=f"workspace:{workspace_id}",
            tab_id=context.tab_id,
            origin=context.origin,
            observation_id=context.observation_id,
            observation_version=context.observation_version,
            observed_at=context.observed_at,
            requires_approval=registration.requires_approval,
            approval_reference=context.approval_reference,
            policy_version=self.policy_runtime.rules.policy_version,
            task_lease_id=str(task_lease.lease_id),
            task_fencing_token=task_lease.fencing_token,
            resource_lease_id=str(resource_record.lease.lease_id) if resource_record else None,
            resource_fencing_token=resource_record.lease.fencing_token if resource_record else None,
        )
        now = self._now()
        decision = self.policy_runtime.authorize(
            context.principal, policy_request, now=now,
        )
        operation_id = OperationId.new()
        intent = OperationIntent(
            operation_id=operation_id,
            task_id=task_lease.task_id,
            attempt_id=task_lease.attempt_id,
            idempotency_key=idempotency_key,
            operation_type=f"tool:{registration.definition.name}@{registration.version}",
            request_hash=arguments_digest,
            created_at=now,
            policy_decision_ref=decision.decision_id,
        )
        operation_type = intent.operation_type
        with self.database.transaction() as unit:
            existing = next(
                (
                    item for item in unit.list_task_operations(task_lease.task_id)
                    if item.idempotency_key == idempotency_key
                ),
                None,
            )
            if existing is not None:
                self._validate_existing_identity(
                    existing, operation_type, arguments_digest,
                )
                operation, created = existing, False
            else:
                prepared_event = DomainEvent.now(
                    event_type="tool.operation_prepared",
                    sequence=unit.next_task_event_sequence(task_lease.task_id),
                    payload={
                        # Durable, non-secret execution envelope for later adapter reconciliation.
                        # Raw tool arguments and approval references are deliberately not persisted.
                        "operation_id": str(operation_id),
                        "call_id": proposal.call_id,
                        "idempotency_key": idempotency_key,
                        "tool_name": registration.definition.name,
                        "tool_version": registration.version,
                        "provider_ref": registration.provider_ref,
                        "provider_version": registration.provider_version,
                        "provider_config_digest": registration.provider_config_digest,
                        "arguments_sha256": arguments_digest,
                        "capability": registration.capability,
                        "action": registration.action,
                        "side_effect": registration.side_effect,
                        "requires_approval": registration.requires_approval,
                        "policy_version": self.policy_runtime.rules.policy_version,
                        "policy_decision_ref": decision.decision_id,
                        "approval_reference_sha256": (
                            sha256(context.approval_reference.encode("utf-8")).hexdigest()
                            if context.approval_reference is not None else None
                        ),
                        "attempt_id": str(task_lease.attempt_id),
                        "task_lease_id": str(task_lease.lease_id),
                        "task_fencing_token": task_lease.fencing_token,
                        "resource_id": str(resource_id) if resource_id is not None else None,
                        "resource_kind": (
                            registration.resource_kind.value
                            if registration.resource_kind is not None else None
                        ),
                        "resource_lease_id": (
                            str(resource_record.lease.lease_id) if resource_record is not None else None
                        ),
                        "resource_fencing_token": (
                            resource_record.lease.fencing_token if resource_record is not None else None
                        ),
                        "tab_id": str(context.tab_id) if context.tab_id is not None else None,
                        "origin": context.origin,
                        "observation_id": context.observation_id,
                        "observation_version": context.observation_version,
                        "observed_at": (
                            context.observed_at.isoformat() if context.observed_at is not None else None
                        ),
                    },
                    workspace_id=workspace_id,
                    task_id=task_lease.task_id,
                    agent_id=task_lease.agent_id,
                    execution_session_id=task_lease.execution_session_id,
                )
                try:
                    operation, created = unit.prepare_operation(
                        intent,
                        prepared_event,
                        lease_id=task_lease.lease_id,
                        fencing_token=task_lease.fencing_token,
                        lease_now=now,
                    )
                except IdempotencyConflict:
                    # A concurrent delivery may have prepared the same key
                    # after our lookup. Re-read it and never invoke twice.
                    existing = next(
                        (
                            item for item in unit.list_task_operations(task_lease.task_id)
                            if item.idempotency_key == idempotency_key
                        ),
                        None,
                    )
                    if existing is None:
                        raise
                    self._validate_existing_identity(
                        existing, operation_type, arguments_digest,
                    )
                    operation, created = existing, False
        if not created:
            return self._replay_or_block(operation, proposal, registration)

        deadline_at = now + timedelta(seconds=registration.timeout_seconds)
        invocation = ToolInvocation(
            call_id=proposal.call_id,
            tool_name=registration.definition.name,
            tool_version=registration.version,
            provider_ref=registration.provider_ref,
            provider_version=registration.provider_version,
            arguments=_freeze(arguments),
            arguments_sha256=arguments_digest,
            operation_id=operation.operation_id,
            task_id=str(task_lease.task_id),
            agent_id=str(task_lease.agent_id),
            resource_id=str(resource_id) if resource_id is not None else None,
            deadline_at=deadline_at,
            is_cancelled=context.cancellation_check,
            execution_session_id=str(task_lease.execution_session_id),
            tab_id=context.tab_id,
            origin=context.origin,
            observation_id=context.observation_id,
            observation_version=context.observation_version,
            observed_at=context.observed_at,
            task_lease_id=task_lease.lease_id,
            task_fencing_token=task_lease.fencing_token,
            resource_lease_id=resource_record.lease.lease_id if resource_record else None,
            resource_fencing_token=resource_record.lease.fencing_token if resource_record else None,
            policy_decision_id=decision.decision_id,
            idempotency_key=idempotency_key,
            approval_reference=context.approval_reference,
        )
        authorized = False
        provider_invoked = False
        guard_entered = False

        def before_side_effect() -> None:
            nonlocal authorized
            current = self._now()
            if context.cancellation_check():
                raise InterruptedError("tool execution was cancelled")
            if current >= deadline_at:
                raise TimeoutError("tool execution deadline expired before side effect")
            self.policy_runtime.revalidate(
                decision,
                context.principal,
                policy_request,
                now=current,
                active_task_lease_id=str(task_lease.lease_id),
                active_task_fencing_token=task_lease.fencing_token,
                active_resource_lease_id=(
                    str(resource_record.lease.lease_id) if resource_record else None
                ),
                active_resource_fencing_token=(
                    resource_record.lease.fencing_token if resource_record else None
                ),
            )
            authorized = True

        @contextmanager
        def side_effect_guard():
            nonlocal guard_entered
            if resource_record is None:
                if context.principal.credential_ref is None:
                    with nullcontext():
                        before_side_effect()
                        guard_entered = True
                        yield
                    return
                try:
                    guard = self.resource_lease_manager.credential_publication_guard(
                        context.principal.credential_ref,
                    )
                    guard.__enter__()
                except CredentialRevoked:
                    raise ToolExecutionNotDispatched("credential_revoked") from None
                except Exception:
                    raise ToolExecutionNotDispatched("dispatch_guard_unavailable") from None
                try:
                    before_side_effect()
                except Exception:
                    guard.__exit__(*sys.exc_info())
                    raise ToolExecutionNotDispatched(
                        "dispatch_authorization_failed"
                    ) from None
                guard_entered = True
                try:
                    yield
                except BaseException:
                    guard.__exit__(*sys.exc_info())
                    raise
                else:
                    guard.__exit__(None, None, None)
                return
            guard = self.resource_lease_manager.publication_guard(
                resource_record.lease.lease_id,
                resource_record.lease.fencing_token,
                task_lease.lease_id,
                task_lease.fencing_token,
                credential_ref=context.principal.credential_ref,
            )
            try:
                guard.__enter__()
            except CredentialRevoked:
                raise ToolExecutionNotDispatched("credential_revoked") from None
            except Exception:
                raise ToolExecutionNotDispatched("dispatch_guard_unavailable") from None
            try:
                try:
                    before_side_effect()
                except Exception:
                    guard.__exit__(*sys.exc_info())
                    raise ToolExecutionNotDispatched(
                        "dispatch_authorization_failed"
                    ) from None
                guard_entered = True
                yield
            except BaseException:
                guard.__exit__(*sys.exc_info())
                raise
            else:
                guard.__exit__(None, None, None)

        try:
            before_side_effect()
            provider_invoked = True
            result = provider.execute(
                invocation,
                before_side_effect=before_side_effect,
                side_effect_guard=side_effect_guard,
            )
            provider_artifacts = []
            if isinstance(result, ToolResultWithArtifacts):
                artifact_total = sum(len(item.data) for item in result.artifacts)
                if artifact_total > registration.max_result_bytes:
                    raise ValueError("provider artifacts exceed the registered byte limit")
                artifact_metadata = []
                for output in result.artifacts:
                    stored = self.artifact_storage.put(io.BytesIO(output.data))
                    if stored.byte_size != len(output.data) or stored.sha256 != sha256(output.data).hexdigest():
                        raise RuntimeError("artifact storage returned an inconsistent provider artifact identity")
                    reference_id = ArtifactReferenceId.new()
                    provider_artifacts.append((output, stored, reference_id))
                    artifact_metadata.append({
                        "reference_id": str(reference_id),
                        "uri": stored.uri,
                        "sha256": stored.sha256,
                        "byte_size": stored.byte_size,
                        "media_type": output.media_type,
                        "file_name": output.file_name,
                    })
                result = dict(result.result)
                result["artifacts"] = artifact_metadata
            if registration.resource_scope_required and not guard_entered:
                raise RuntimeError("provider returned without entering the registered resource guard")
            if registration.side_effect and not (authorized and guard_entered):
                raise RuntimeError("provider returned without policy authorization inside the resource guard")
            if context.cancellation_check():
                raise InterruptedError("tool execution was cancelled before result acceptance")
            if self._now() >= deadline_at:
                raise TimeoutError("tool execution deadline expired before result acceptance")
            result_bytes = json.dumps(
                result, sort_keys=True, separators=(",", ":"),
                ensure_ascii=False, allow_nan=False,
            ).encode("utf-8")
            if len(result_bytes) > registration.max_result_bytes:
                raise ValueError("tool result exceeds the registered byte limit")
            artifact = self.artifact_storage.put(io.BytesIO(result_bytes))
            if artifact.byte_size != len(result_bytes) or artifact.sha256 != sha256(result_bytes).hexdigest():
                raise RuntimeError("artifact storage returned an inconsistent content identity")
            completed_at = self._now()
            with self.database.transaction() as unit:
                unit.artifacts.register_object(
                    unit.connection,
                    artifact,
                    media_type="application/json",
                    retention_class=registration.result_retention_class,
                    created_at=completed_at,
                )
                for output, stored, reference_id in provider_artifacts:
                    unit.artifacts.register_object(
                        unit.connection,
                        stored,
                        media_type=output.media_type,
                        retention_class=registration.result_retention_class,
                        created_at=completed_at,
                    )
                    unit.artifacts.create_reference(
                        unit.connection,
                        stored,
                        owner_type="tool_invocation",
                        owner_id=proposal.call_id,
                        scope=ScopeRef(ScopeType.WORKSPACE, workspace_id),
                        reference_id=reference_id,
                        created_at=completed_at,
                    )
                completed_event = DomainEvent.now(
                    event_type="tool.operation_succeeded",
                    sequence=unit.next_task_event_sequence(task_lease.task_id),
                    payload={
                        "call_id": proposal.call_id,
                        "operation_id": str(operation.operation_id),
                        "tool_name": registration.definition.name,
                        "status": OperationStatus.SUCCEEDED.value,
                        "result_sha256": artifact.sha256,
                    },
                    workspace_id=workspace_id,
                    task_id=task_lease.task_id,
                    agent_id=task_lease.agent_id,
                    execution_session_id=task_lease.execution_session_id,
                )
                completed, changed = unit.complete_operation(
                    operation.operation_id,
                    OperationStatus.SUCCEEDED,
                    completed_event,
                    result_ref=f"sha256:{artifact.sha256}",
                    lease_id=task_lease.lease_id,
                    fencing_token=task_lease.fencing_token,
                    lease_now=completed_at,
                )
            if not changed or completed.status is not OperationStatus.SUCCEEDED:
                raise RuntimeError("operation journal did not commit the successful result")
            return ToolExecutionResult(
                proposal.call_id,
                operation.operation_id,
                OperationStatus.SUCCEEDED,
                json.loads(result_bytes),
                artifact,
                f"sha256:{artifact.sha256}",
            )
        except Exception as error:
            status = (
                OperationStatus.FAILED
                if isinstance(error, ToolExecutionNotDispatched)
                else (
                    OperationStatus.OUTCOME_UNKNOWN
                    if registration.side_effect and provider_invoked
                    else OperationStatus.FAILED
                )
            )
            error_code = (
                error.error_code
                if isinstance(error, (ToolExecutionNotDispatched, ToolExecutionOutcomeUnknown))
                else type(error).__name__
            )
            try:
                self._complete_failure(
                    operation,
                    proposal,
                    registration,
                    task_lease,
                    workspace_id,
                    status,
                    error_code,
                )
            except Exception:
                # Leave the durable operation prepared for reconciliation if
                # completion itself cannot be committed.
                pass
            raise ToolExecutionError(operation.operation_id, status, error_code) from None

    @staticmethod
    def _validate_existing_identity(
        operation: OperationRecord,
        operation_type: str,
        arguments_digest: str,
    ) -> None:
        if (
            operation.operation_type != operation_type
            or operation.request_hash != arguments_digest
        ):
            raise IdempotencyConflict(
                "idempotency key was previously used for a different tool request"
            )

    def _complete_failure(
        self,
        operation: OperationRecord,
        proposal: ToolCallProposal,
        registration,
        task_lease,
        workspace_id,
        status: OperationStatus,
        error_code: str,
    ) -> None:
        completed_at = self._now()
        with self.database.transaction() as unit:
            event = DomainEvent.now(
                event_type=(
                    "tool.operation_outcome_unknown"
                    if status is OperationStatus.OUTCOME_UNKNOWN
                    else "tool.operation_failed"
                ),
                sequence=unit.next_task_event_sequence(task_lease.task_id),
                payload={
                    "call_id": proposal.call_id,
                    "operation_id": str(operation.operation_id),
                    "tool_name": registration.definition.name,
                    "status": status.value,
                    "error_code": error_code[:64],
                },
                workspace_id=workspace_id,
                task_id=task_lease.task_id,
                agent_id=task_lease.agent_id,
                execution_session_id=task_lease.execution_session_id,
            )
            unit.complete_operation(
                operation.operation_id,
                status,
                event,
                error_code=error_code[:64],
                lease_id=task_lease.lease_id,
                fencing_token=task_lease.fencing_token,
                lease_now=completed_at,
            )

    def _replay_or_block(self, operation, proposal, registration) -> ToolExecutionResult:
        if operation.status is not OperationStatus.SUCCEEDED or not operation.result_ref:
            raise ToolOperationNotReplayable(operation.operation_id, operation.status)
        prefix = "sha256:"
        if not operation.result_ref.startswith(prefix):
            raise ToolOperationNotReplayable(operation.operation_id, operation.status)
        digest = operation.result_ref[len(prefix):]
        with self.database.transaction() as unit:
            stored = unit.artifacts.get_object(unit.connection, digest)
        if stored is None or stored.state is not ArtifactObjectState.AVAILABLE:
            raise ToolOperationNotReplayable(operation.operation_id, operation.status)
        artifact = ArtifactRef(digest, stored.byte_size)
        with self.artifact_storage.open_verified(artifact) as stream:
            payload = stream.read(registration.max_result_bytes + 1)
        if len(payload) > registration.max_result_bytes:
            raise ToolOperationNotReplayable(operation.operation_id, operation.status)
        try:
            result = json.loads(payload)
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise ToolOperationNotReplayable(operation.operation_id, operation.status) from None
        return ToolExecutionResult(
            proposal.call_id,
            operation.operation_id,
            OperationStatus.SUCCEEDED,
            result,
            artifact,
            operation.result_ref,
            replayed=True,
        )

    def _now(self) -> datetime:
        value = self.clock()
        if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("clock must return a timezone-aware datetime")
        return value.astimezone(timezone.utc)


def _freeze(value: object) -> object:
    if isinstance(value, dict):
        return MappingProxyType({key: _freeze(item) for key, item in value.items()})
    if isinstance(value, list):
        return tuple(_freeze(item) for item in value)
    return value
