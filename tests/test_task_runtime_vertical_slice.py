"""Integrated durable Task lifecycle slice with a trusted test principal.

This test composes PolicyRuntime, durable Task/Agent/lease/operation/verification
primitives and the root-confined LocalWorkspaceFileAdapter. It runs with a synthetic
principal in ordinary CI and with a verified Keycloak test principal plus action-bound
approval in the isolated OIDC CI fixture; neither path is production authentication.
"""
from dataclasses import replace
from datetime import datetime, timezone
from hashlib import sha256
import io
import tempfile
import unittest
from pathlib import Path

from tests.test_keycloak_oidc_policy_fixture import (
    OIDC_AUDIENCE, OIDC_BASE_URL, OIDC_CLIENT_ID, _SQLiteApprovalFixture,
    _access_token, _json_request,
)
from age_new.keycloak_oidc import KeycloakOIDCConfig, KeycloakOIDCPrincipalResolver

from age_new.agent_runtime import AgentRuntime
from age_new.artifacts import LocalFilesystemArtifactStorage
from age_new.domain import (
    AcceptanceCriterion, AgentState, AttemptId, ConversationId, CriterionVerification,
    ExecutionSessionId, OperationId, Task, TaskContract, TaskId, TaskState,
    TabId, VerificationStatus, WorkflowId, WorkspaceId,
)
from age_new.domain.events import DomainEvent
from age_new.domain.ids import ResourceId
from age_new.domain.resource_leases import ResourceAccessMode, ResourceKind
from age_new.fair_scheduler import FairTaskScheduler, PriorityClass
from age_new.local_file_adapter import LocalWorkspaceFileAdapter
from age_new.persistence import (
    OperationIntent, OperationStatus, OutboxDispatcher, SQLiteDatabase,
)
from age_new.policy_runtime import (
    PolicyActionRequest, PolicyPrincipal, PolicyRules, PolicyRuntime,
)
from age_new.resource_lease_manager import (
    ResourceLeaseManager, ResourceLeaseRequest,
)
from age_new.task_assignment import TaskAssignmentService
from age_new.task_leases import TaskLeaseManager
from age_new.task_supervisor import TaskSupervisor, TaskSupervisorTransport


class TaskRuntimeVerticalSliceTests(unittest.TestCase):
    def test_ready_task_is_admitted_assigned_executed_verified_and_committed_terminal(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            database = SQLiteDatabase(root / "task-runtime.sqlite3")
            database.initialize()
            oidc_principal = None
            if OIDC_BASE_URL:
                issuer = f"{OIDC_BASE_URL}/realms/age-new-test"
                metadata = _json_request(f"{issuer}/.well-known/openid-configuration")
                self.assertEqual(metadata.get("issuer"), issuer)
                oidc_config = KeycloakOIDCConfig(
                    issuer=issuer,
                    audience=OIDC_AUDIENCE,
                    authorized_party=OIDC_CLIENT_ID,
                    jwks_uri=metadata["jwks_uri"],
                    revocation_endpoint=metadata["revocation_endpoint"],
                    role_capabilities={
                        "browser.click": frozenset({"browser.click"}),
                        "workspace.file.write": frozenset({"workspace.file.write"}),
                    },
                    workspace_claim="workspace_id",
                )
                oidc_principal = KeycloakOIDCPrincipalResolver(oidc_config).resolve(
                    _access_token(),
                )
            workspace_id = WorkspaceId(
                oidc_principal.workspace_id if oidc_principal else "workspace-task-slice",
            )
            workflow_id = WorkflowId("workflow-task-slice")
            task_id = TaskId("task-runtime-slice")
            permission = "workspace.file.write"
            now = datetime.now(timezone.utc)

            agent_runtime = AgentRuntime(database)
            agent = agent_runtime.ensure_primary_agent(
                workspace_id,
                TabId("tab-task-slice"),
                ConversationId("conversation-task-slice"),
            )
            task = Task(
                TaskContract(
                    task_id=task_id,
                    workspace_id=workspace_id,
                    goal="Write and verify one synthetic workspace artifact",
                    scope="A single temporary test file; no external side effects",
                    acceptance_criteria=(
                        AcceptanceCriterion(
                            "artifact-written",
                            "The expected artifact is durably written and hash-verified",
                            ("operation-succeeded", "sha256-artifact"),
                        ),
                    ),
                    permissions=(permission,),
                    created_by_principal_id=(
                        oidc_principal.principal_id
                        if oidc_principal is not None
                        else "synthetic-task-slice-principal"
                    ),
                ),
                workflow_id=workflow_id,
                created_at=now,
                updated_at=now,
            )

            supervisor = TaskSupervisor(database)
            with database.transaction() as unit:
                created_event = DomainEvent.now(
                    event_type="task.created",
                    sequence=1,
                    payload={"state": task.state.value},
                    workspace_id=workspace_id,
                    task_id=task_id,
                )
                unit.create_task(task, created_event)
                current = unit.get_task(task_id)
                planned = current.task.transition(TaskState.PLANNED, at=datetime.now(timezone.utc))
                planned_event = DomainEvent.now(
                    event_type="task.state_changed",
                    sequence=unit.next_task_event_sequence(task_id),
                    payload={"state": planned.state.value},
                    workspace_id=workspace_id,
                    task_id=task_id,
                )
                unit.update_task(planned, planned_event, expected_version=current.version)

                current = unit.get_task(task_id)
                ready = current.task.transition(TaskState.READY, at=datetime.now(timezone.utc))
                ready_event = DomainEvent.now(
                    event_type="task.state_changed",
                    sequence=unit.next_task_event_sequence(task_id),
                    payload={"state": ready.state.value},
                    workspace_id=workspace_id,
                    task_id=task_id,
                )
                unit.update_task(
                    ready,
                    ready_event,
                    expected_version=current.version,
                    outbox_destinations=(TaskSupervisorTransport.DESTINATION,),
                )

            transport = TaskSupervisorTransport(supervisor)
            dispatcher = OutboxDispatcher(
                database, transport, worker_id="task-runtime-slice-supervisor",
            )
            ready_delivery = dispatcher.dispatch_once()
            self.assertEqual((ready_delivery.claimed, ready_delivery.delivered), (1, 1))
            with database.transaction() as unit:
                decision = unit.get_supervisor_decision(ready_event.event_id)
                durable_ready = unit.get_task(task_id)
            self.assertEqual(decision.decision.action.value, "ready_for_admission")
            self.assertEqual(durable_ready.task.state, TaskState.READY)

            scheduler = FairTaskScheduler(
                max_queue_size=8,
                aging_interval_seconds=30,
                clock=lambda: 1.0,
            )
            scheduler.enqueue(str(task_id), str(workspace_id), PriorityClass.NORMAL)
            admitted = scheduler.dequeue()
            self.assertEqual(admitted.task_id, str(task_id))

            assignment = TaskAssignmentService(database).assign(
                task_id,
                agent.agent.contract.agent_id,
                AttemptId("attempt-task-slice-1"),
                ExecutionSessionId("session-task-slice-1"),
                lease_ttl_seconds=300,
            )
            self.assertEqual(assignment.task.task.state, TaskState.ASSIGNED)
            self.assertEqual(assignment.agent.agent.state, AgentState.ACTIVE)
            task_lease = assignment.lease.lease

            resource_manager = ResourceLeaseManager(database)
            resource = resource_manager.acquire(
                task_id,
                agent.agent.contract.agent_id,
                task_lease.attempt_id,
                task_lease.execution_session_id,
                task_lease.lease_id,
                task_lease.fencing_token,
                ResourceLeaseRequest(
                    ResourceId("workspace-file-resource"),
                    ResourceKind.FILE,
                    ResourceAccessMode.EXCLUSIVE,
                ),
                ttl_seconds=300,
            )

            running_at = datetime.now(timezone.utc)
            with database.transaction() as unit:
                current = unit.get_task(task_id)
                running = current.task.transition(TaskState.RUNNING, at=running_at)
                running_event = DomainEvent.now(
                    event_type="task.state_changed",
                    sequence=unit.next_task_event_sequence(task_id),
                    payload={"state": running.state.value},
                    workspace_id=workspace_id,
                    task_id=task_id,
                    agent_id=agent.agent.contract.agent_id,
                    execution_session_id=task_lease.execution_session_id,
                )
                unit.update_task(
                    running,
                    running_event,
                    expected_version=current.version,
                    lease_id=task_lease.lease_id,
                    fencing_token=task_lease.fencing_token,
                    lease_now=running_at,
                )

            payload = b"age-new-task-runtime-vertical-slice"
            request_hash = LocalWorkspaceFileAdapter.write_request_sha256(
                "result.txt", payload,
            )
            policy_principal = oidc_principal or PolicyPrincipal(
                principal_id="synthetic-task-slice-principal",
                workspace_id=str(workspace_id),
                capabilities=frozenset({permission}),
                resource_scopes=frozenset({f"workspace:{workspace_id}"}),
            )
            self.assertIn(permission, policy_principal.capabilities)
            policy_rules = PolicyRules(
                policy_version="task-slice-policy-v1",
                allowed_capabilities=frozenset({permission}),
                allowed_origins=frozenset(),
                max_observation_age_seconds=30,
                max_decision_age_seconds=10,
            )
            policy_request = PolicyActionRequest(
                principal_id=policy_principal.principal_id,
                workspace_id=str(workspace_id),
                task_id=str(task_id),
                agent_id=str(agent.agent.contract.agent_id),
                capability=permission,
                action="write_file",
                arguments_sha256=request_hash,
                resource_scope=f"workspace:{workspace_id}",
                tab_id=None,
                origin=None,
                observation_id=None,
                observation_version=None,
                observed_at=None,
                requires_approval=oidc_principal is not None,
                approval_reference=None,
                policy_version="task-slice-policy-v1",
                task_lease_id=str(task_lease.lease_id),
                task_fencing_token=task_lease.fencing_token,
                resource_lease_id=str(resource.lease.lease_id),
                resource_fencing_token=resource.lease.fencing_token,
            )
            approval_fixture = None
            if oidc_principal is not None:
                approval_fixture = _SQLiteApprovalFixture(
                    clock=lambda: datetime.now(timezone.utc),
                )
                self.addCleanup(approval_fixture.close)
                policy_request = replace(
                    policy_request,
                    approval_reference=approval_fixture.issue(policy_request),
                )
            policy_runtime = PolicyRuntime(
                policy_rules,
                approval_verifier=approval_fixture.verify if approval_fixture else None,
            )
            policy_decision = policy_runtime.authorize(
                policy_principal, policy_request, now=datetime.now(timezone.utc),
            )
            operation_id = OperationId("operation-task-slice-write")
            intent = OperationIntent(
                operation_id=operation_id,
                task_id=task_id,
                attempt_id=task_lease.attempt_id,
                idempotency_key="task-slice-write-v1",
                operation_type=permission,
                request_hash=request_hash,
                created_at=datetime.now(timezone.utc),
                policy_decision_ref=policy_decision.decision_id,
            )
            with database.transaction() as unit:
                prepared_event = DomainEvent.now(
                    event_type="operation.prepared",
                    sequence=unit.next_task_event_sequence(task_id),
                    payload={"operation_id": str(operation_id)},
                    workspace_id=workspace_id,
                    task_id=task_id,
                    agent_id=agent.agent.contract.agent_id,
                    execution_session_id=task_lease.execution_session_id,
                )
                prepared, created = unit.prepare_operation(
                    intent,
                    prepared_event,
                    lease_id=task_lease.lease_id,
                    fencing_token=task_lease.fencing_token,
                    lease_now=datetime.now(timezone.utc),
                )
            self.assertTrue(created)
            self.assertEqual(prepared.status, OperationStatus.PREPARED)

            # The publication guard re-reads both authoritative lease records
            # while holding SQLite's writer lock. This callback rechecks the
            # immutable PolicyRuntime decision without opening a nested transaction.
            def revalidate_policy():
                policy_runtime.revalidate(
                    policy_decision,
                    policy_principal,
                    policy_request,
                    now=datetime.now(timezone.utc),
                    active_task_lease_id=str(task_lease.lease_id),
                    active_task_fencing_token=task_lease.fencing_token,
                    active_resource_lease_id=str(resource.lease.lease_id),
                    active_resource_fencing_token=resource.lease.fencing_token,
                )

            workspace_root = root / "workspace"
            workspace_root.mkdir(mode=0o700)
            with LocalWorkspaceFileAdapter(workspace_root, max_file_bytes=4096) as adapter:
                write_result = adapter.write_file(
                    "result.txt",
                    payload,
                    expected_request_sha256=request_hash,
                    before_publish=revalidate_policy,
                    publication_guard=lambda: resource_manager.publication_guard(
                        resource.lease.lease_id,
                        resource.lease.fencing_token,
                        task_lease.lease_id,
                        task_lease.fencing_token,
                    ),
                )
                result_bytes = adapter.read_verified(
                    "result.txt",
                    expected_sha256=write_result.sha256,
                    before_read=revalidate_policy,
                    read_guard=lambda: resource_manager.publication_guard(
                        resource.lease.lease_id,
                        resource.lease.fencing_token,
                        task_lease.lease_id,
                        task_lease.fencing_token,
                    ),
                )
            self.assertEqual(result_bytes, payload)

            artifact_storage = LocalFilesystemArtifactStorage(
                root / "operation-artifacts", max_bytes=4096,
            )
            artifact_reference = artifact_storage.put(io.BytesIO(result_bytes))
            completed_at = datetime.now(timezone.utc)
            with database.transaction() as unit:
                unit.artifacts.register_object(
                    unit.connection,
                    artifact_reference,
                    media_type="application/octet-stream",
                    retention_class="test",
                    created_at=completed_at,
                )
                completed_event = DomainEvent.now(
                    event_type="operation.reconciled",
                    sequence=unit.next_task_event_sequence(task_id),
                    payload={
                        "operation_id": str(operation_id),
                        "status": OperationStatus.SUCCEEDED.value,
                        "result_sha256": artifact_reference.sha256,
                    },
                    workspace_id=workspace_id,
                    task_id=task_id,
                    agent_id=agent.agent.contract.agent_id,
                    execution_session_id=task_lease.execution_session_id,
                )
                operation, changed = unit.complete_operation(
                    operation_id,
                    OperationStatus.SUCCEEDED,
                    completed_event,
                    result_ref=f"sha256:{artifact_reference.sha256}",
                    lease_id=task_lease.lease_id,
                    fencing_token=task_lease.fencing_token,
                    lease_now=completed_at,
                )
            self.assertTrue(changed)
            self.assertEqual(operation.status, OperationStatus.SUCCEEDED)

            # Independent verifier: it is not the assigned Agent and reads the
            # published bytes through the storage adapter before signing success.
            with artifact_storage.open_verified(artifact_reference) as stream:
                verified_bytes = stream.read()
            self.assertEqual(sha256(verified_bytes).hexdigest(), artifact_reference.sha256)
            verifier_id = "independent-test-verifier"
            verification = CriterionVerification(
                "artifact-written",
                VerificationStatus.PASSED,
                (
                    f"operation:{operation_id}",
                    f"sha256:{artifact_reference.sha256}",
                ),
                verifier_id,
                datetime.now(timezone.utc),
            )

            finished_at = datetime.now(timezone.utc)
            with database.transaction() as unit:
                current = unit.get_task(task_id)
                verified_task = current.task.with_verification(verification)
                verified_task = verified_task.reconcile_side_effects()
                succeeded = verified_task.transition(TaskState.SUCCEEDED, at=finished_at)
                succeeded_event = DomainEvent.now(
                    event_type="task.state_changed",
                    sequence=unit.next_task_event_sequence(task_id),
                    payload={
                        "state": succeeded.state.value,
                        "verification_status": succeeded.verification_status.value,
                        "side_effects_reconciled": succeeded.side_effects_reconciled,
                    },
                    workspace_id=workspace_id,
                    task_id=task_id,
                    agent_id=agent.agent.contract.agent_id,
                    execution_session_id=task_lease.execution_session_id,
                )
                unit.update_task(
                    succeeded,
                    succeeded_event,
                    expected_version=current.version,
                    lease_id=task_lease.lease_id,
                    fencing_token=task_lease.fencing_token,
                    lease_now=finished_at,
                )
                # Route only the Task state event to the Task Supervisor. Lease
                # revocation events have their own consumers and must not be
                # delivered to a transport that accepts only task.* events.
                unit.enqueue_outbox(
                    succeeded_event.event_id,
                    TaskSupervisorTransport.DESTINATION,
                )

            terminal_delivery = dispatcher.dispatch_once()
            self.assertEqual((terminal_delivery.claimed, terminal_delivery.delivered), (1, 1))
            with database.transaction() as unit:
                terminal_decision = unit.get_supervisor_decision(succeeded_event.event_id)
                final_task = unit.get_task(task_id)
                final_agent = unit.get_agent(agent.agent.contract.agent_id)
                final_operation = unit.get_operation(operation_id)
                final_resource = unit.get_resource_lease(resource.lease.lease_id)

            self.assertEqual(final_task.task.state, TaskState.SUCCEEDED)
            self.assertEqual(final_task.task.verification_status, VerificationStatus.PASSED)
            self.assertTrue(final_task.task.side_effects_reconciled)
            self.assertEqual(final_agent.agent.state, AgentState.DORMANT)
            self.assertEqual(final_operation.status, OperationStatus.SUCCEEDED)
            self.assertEqual(final_operation.result_ref, f"sha256:{artifact_reference.sha256}")
            self.assertEqual(
                final_operation.policy_decision_ref, policy_decision.decision_id,
            )
            self.assertEqual(final_resource.lease.status.value, "revoked")
            self.assertEqual(terminal_decision.decision.action.value, "terminal")
            self.assertEqual(policy_decision.policy_version, "task-slice-policy-v1")


if __name__ == "__main__":
    unittest.main()
