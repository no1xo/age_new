"""End-to-end policy-bound tool execution against local durable primitives."""
from dataclasses import replace
from datetime import datetime, timezone
import importlib.util
from hashlib import sha256
import tempfile
import unittest
from pathlib import Path

from age_new.agent_runtime import AgentRuntime
from age_new.artifacts import LocalFilesystemArtifactStorage
from age_new.domain import (
    AcceptanceCriterion, AttemptId, ConversationId, ExecutionSessionId,
    Task, TaskContract, TaskId, TaskState, TabId, WorkflowId, WorkspaceId,
)
from age_new.domain.events import DomainEvent
from age_new.domain.ids import ResourceId
from age_new.domain.resource_leases import ResourceAccessMode, ResourceKind
from age_new.persistence import SQLiteDatabase
from age_new.persistence.operation_journal import IdempotencyConflict
from age_new.policy_runtime import PolicyPrincipal, PolicyRules, PolicyRuntime
from age_new.resource_lease_manager import ResourceLeaseManager, ResourceLeaseRequest
from age_new.task_assignment import TaskAssignmentService
from age_new.task_leases import TaskLeaseManager
from age_new.tool_executor import (
    ToolExecutionContext,
    ToolExecutionError,
    ToolExecutor,
)
from age_new.model_registry import ToolCallProposal, ToolDefinition
from age_new.tool_registry import ToolRegistration, ToolRegistry


_CAPABILITY = "workspace.file.write"
_RESOURCE_ID = ResourceId("workspace-file:result.txt")


class _WorkspaceWriter:
    provider_ref = "test-workspace-writer"
    provider_version = "1.0.0"
    provider_config_digest = sha256(b"test-workspace-writer-config").hexdigest()
    resource_kind = ResourceKind.FILE

    def __init__(self, *, use_guard=True):
        self.calls = 0
        self.effects = 0
        self.use_guard = use_guard

    def resource_id(self, arguments):
        return ResourceId("workspace-file:" + arguments["path"])

    def execute(self, invocation, *, before_side_effect, side_effect_guard):
        self.calls += 1
        if self.use_guard:
            before_side_effect()
            with side_effect_guard():
                self.effects += 1
        return {"path": invocation.arguments["path"], "written": True}


def _schema():
    return {
        "type": "object",
        "properties": {
            "path": {"type": "string", "minLength": 1, "maxLength": 128},
            "content": {"type": "string", "maxLength": 1024},
        },
        "required": ["path", "content"],
        "additionalProperties": False,
    }


def _registry(provider):
    registry = ToolRegistry()
    registry.register_provider(provider)
    registry.register_tool(ToolRegistration(
        definition=ToolDefinition.from_schema(
            "workspace_write_v1", _schema(), "Write a file in the assigned workspace",
        ),
        version="1.0.0",
        provider_ref=provider.provider_ref,
        provider_version=provider.provider_version,
        provider_config_digest=provider.provider_config_digest,
        capability=_CAPABILITY,
        action="write_file",
        resource_kind=ResourceKind.FILE,
        requires_approval=False,
        result_retention_class="standard",
        side_effect=True,
        resource_scope_required=True,
        idempotency_required=True,
        max_argument_bytes=2048,
        max_result_bytes=4096,
        timeout_seconds=10,
    ))
    return registry.freeze()


@unittest.skipUnless(importlib.util.find_spec("jsonschema"), "install the optional tools extra")
class ToolExecutorTests(unittest.TestCase):
    def _runtime(self, root, provider):
        database = SQLiteDatabase(root / "tool-executor.sqlite3")
        database.initialize()
        workspace_id = WorkspaceId("workspace-tool-executor")
        agent = AgentRuntime(database).ensure_primary_agent(
            workspace_id, TabId("tool-executor-tab"),
            ConversationId("tool-executor-conversation"),
        )
        task_id = TaskId("task-tool-executor")
        now = datetime.now(timezone.utc)
        task = Task(
            TaskContract(
                task_id=task_id,
                workspace_id=workspace_id,
                goal="Execute one bounded test tool",
                scope="Temporary local test workspace only",
                acceptance_criteria=(
                    AcceptanceCriterion(
                        "tool-result",
                        "The registered tool returns its expected result",
                        ("tool-result-recorded",),
                    ),
                ),
                permissions=(_CAPABILITY,),
            ),
            workflow_id=WorkflowId("workflow-tool-executor"),
            created_at=now,
            updated_at=now,
        )
        with database.transaction() as unit:
            created = DomainEvent.now(
                event_type="task.created", sequence=1,
                payload={"state": task.state.value},
                workspace_id=workspace_id, task_id=task_id,
            )
            unit.create_task(task, created)
            current = unit.get_task(task_id)
            planned = current.task.transition(TaskState.PLANNED, at=datetime.now(timezone.utc))
            unit.update_task(
                planned,
                DomainEvent.now(
                    event_type="task.state_changed",
                    sequence=unit.next_task_event_sequence(task_id),
                    payload={"state": planned.state.value},
                    workspace_id=workspace_id, task_id=task_id,
                ),
                expected_version=current.version,
            )
            current = unit.get_task(task_id)
            ready = current.task.transition(TaskState.READY, at=datetime.now(timezone.utc))
            unit.update_task(
                ready,
                DomainEvent.now(
                    event_type="task.state_changed",
                    sequence=unit.next_task_event_sequence(task_id),
                    payload={"state": ready.state.value},
                    workspace_id=workspace_id, task_id=task_id,
                ),
                expected_version=current.version,
            )
        assignment = TaskAssignmentService(database).assign(
            task_id,
            agent.agent.contract.agent_id,
            AttemptId("attempt-tool-executor"),
            ExecutionSessionId("session-tool-executor"),
            lease_ttl_seconds=120,
        )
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
                _RESOURCE_ID, ResourceKind.FILE, ResourceAccessMode.EXCLUSIVE,
            ),
            ttl_seconds=120,
        )
        with database.transaction() as unit:
            current = unit.get_task(task_id)
            running = current.task.transition(TaskState.RUNNING, at=datetime.now(timezone.utc))
            unit.update_task(
                running,
                DomainEvent.now(
                    event_type="task.state_changed",
                    sequence=unit.next_task_event_sequence(task_id),
                    payload={"state": running.state.value},
                    workspace_id=workspace_id, task_id=task_id,
                    agent_id=agent.agent.contract.agent_id,
                    execution_session_id=task_lease.execution_session_id,
                ),
                expected_version=current.version,
                lease_id=task_lease.lease_id,
                fencing_token=task_lease.fencing_token,
                lease_now=datetime.now(timezone.utc),
            )
        principal = PolicyPrincipal(
            principal_id="tool-executor-test-principal",
            workspace_id=str(workspace_id),
            capabilities=frozenset({_CAPABILITY}),
            resource_scopes=frozenset({f"workspace:{workspace_id}"}),
        )
        policy = PolicyRuntime(PolicyRules(
            policy_version="tool-executor-policy-v1",
            allowed_capabilities=frozenset({_CAPABILITY}),
            allowed_origins=frozenset(),
            max_observation_age_seconds=30,
            max_decision_age_seconds=10,
        ))
        context = ToolExecutionContext(
            principal=principal,
            task_lease_id=task_lease.lease_id,
            task_fencing_token=task_lease.fencing_token,
            resource_lease_id=resource.lease.lease_id,
            resource_fencing_token=resource.lease.fencing_token,
        )
        artifact_storage = LocalFilesystemArtifactStorage(
            root / "tool-results", max_bytes=4096,
        )
        executor = ToolExecutor(
            _registry(provider), policy, TaskLeaseManager(database),
            resource_manager, database, artifact_storage,
        )
        return executor, provider, context, database

    def test_executes_once_through_policy_resource_fence_and_durable_result(self):
        with tempfile.TemporaryDirectory() as temporary:
            provider = _WorkspaceWriter()
            executor, provider, context, database = self._runtime(
                Path(temporary), provider,
            )
            proposal = ToolCallProposal(
                "call-tool-1", "workspace_write_v1",
                '{"path":"result.txt","content":"bounded test"}',
            )
            result = executor.execute(
                proposal, context, idempotency_key="task-tool-call-1",
            )
            self.assertEqual(result.status.value, "succeeded")
            self.assertEqual(result.result, {"path": "result.txt", "written": True})
            self.assertEqual(provider.calls, 1)
            self.assertEqual(provider.effects, 1)
            with database.transaction() as unit:
                operation = unit.get_operation(result.operation_id)
                artifact = unit.artifacts.get_object(
                    unit.connection, result.artifact.sha256,
                )
            self.assertEqual(operation.status.value, "succeeded")
            self.assertEqual(operation.result_ref, result.result_ref)
            self.assertEqual(artifact.byte_size, result.artifact.byte_size)

            replay = executor.execute(
                proposal, context, idempotency_key="task-tool-call-1",
            )
            self.assertTrue(replay.replayed)
            self.assertEqual(replay.result, result.result)
            self.assertEqual(replay.operation_id, result.operation_id)
            self.assertEqual(provider.calls, 1)
            self.assertEqual(provider.effects, 1)
            changed_proposal = ToolCallProposal(
                "call-tool-1-changed", "workspace_write_v1",
                '{"path":"result.txt","content":"different payload"}',
            )
            with self.assertRaises(IdempotencyConflict):
                executor.execute(
                    changed_proposal, context,
                    idempotency_key="task-tool-call-1",
                )
            self.assertEqual(provider.calls, 1)
            self.assertEqual(provider.effects, 1)

    def test_cancellation_before_provider_invocation_is_recorded_as_failed(self):
        with tempfile.TemporaryDirectory() as temporary:
            provider = _WorkspaceWriter()
            executor, provider, context, database = self._runtime(
                Path(temporary), provider,
            )
            cancelled_context = replace(
                context, cancellation_check=lambda: True,
            )
            proposal = ToolCallProposal(
                "call-tool-cancelled", "workspace_write_v1",
                '{"path":"result.txt","content":"cancelled"}',
            )
            with self.assertRaises(ToolExecutionError) as raised:
                executor.execute(
                    proposal, cancelled_context,
                    idempotency_key="task-tool-call-cancelled",
                )
            self.assertEqual(raised.exception.status.value, "failed")
            self.assertEqual(provider.calls, 0)
            with database.transaction() as unit:
                operation = unit.get_operation(raised.exception.operation_id)
            self.assertEqual(operation.status.value, "failed")

    def test_side_effect_provider_must_enter_the_policy_resource_guard(self):
        with tempfile.TemporaryDirectory() as temporary:
            provider = _WorkspaceWriter(use_guard=False)
            executor, provider, context, database = self._runtime(
                Path(temporary), provider,
            )
            proposal = ToolCallProposal(
                "call-tool-2", "workspace_write_v1",
                '{"path":"result.txt","content":"must not be trusted"}',
            )
            with self.assertRaises(ToolExecutionError) as raised:
                executor.execute(
                    proposal, context, idempotency_key="task-tool-call-2",
                )
            self.assertEqual(raised.exception.status.value, "outcome_unknown")
            with database.transaction() as unit:
                operation = unit.get_operation(raised.exception.operation_id)
            self.assertEqual(operation.status.value, "outcome_unknown")
            self.assertEqual(provider.calls, 1)
            self.assertEqual(provider.effects, 0)


if __name__ == "__main__":
    unittest.main()
