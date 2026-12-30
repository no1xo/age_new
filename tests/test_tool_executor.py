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
from age_new.context_compiler import (
    CompiledContext, ContextBudget, ContextCompilationRequest, ContextCompiler, ContextLayer,
    ContextSegment, TokenCount,
)
from age_new.domain import (
    AcceptanceCriterion, AttemptId, ConversationId, ExecutionSessionId,
    ContextAssemblyId, ContextQueryId, Task, TaskContract, TaskId, TaskState,
    TabId, WorkflowId, WorkspaceId,
)
from age_new.domain.events import DomainEvent
from age_new.domain.contexts import ContextAssembly
from age_new.domain.graph import ScopeRef, ScopeType
from age_new.domain.ids import ModelId, OperationId, ResourceId
from age_new.domain.resource_leases import ResourceAccessMode, ResourceKind
from age_new.persistence import SQLiteDatabase
from age_new.persistence.operation_journal import IdempotencyConflict, OperationStatus
from age_new.persistence.recovery import RecoveryDisposition, RecoveryPlanner
from age_new.policy_runtime import PolicyPrincipal, PolicyRules, PolicyRuntime
from age_new.resource_lease_manager import ResourceLeaseManager, ResourceLeaseRequest
from age_new.task_assignment import TaskAssignmentService
from age_new.task_leases import TaskLeaseManager
from age_new.tool_executor import (
    ToolExecutionContext,
    ToolExecutionError,
    ToolExecutionNotDispatched,
    ToolExecutionOutcomeUnknown,
    ToolExecutor,
)
from age_new.model_registry import (
    InferenceDispatcher, InferenceRequest, InferenceResponse, ModelCapability,
    ModelDescriptor, ModelModality, ModelRegistry, ProviderRegistry,
    ToolCallProposal, ToolCallResultStatus, ToolDefinition,
)
from age_new.native_tool_calls import NativeToolCallCoordinator
from age_new.token_usage import TokenUsageRecord, TokenUsageSource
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
            credential_ref="c" * 64,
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

    def test_native_tool_response_executes_and_builds_budgeted_provider_followup(self):
        class WordCounter:
            def count_tokens(self, text):
                return TokenCount(len(text.split()), "tool-round-tokenizer", True)

        with tempfile.TemporaryDirectory() as temporary:
            provider = _WorkspaceWriter()
            executor, provider, context, database = self._runtime(
                Path(temporary), provider,
            )
            now = datetime.now(timezone.utc)
            model_id = ModelId("native-tool-model")
            scope = ScopeRef(ScopeType.WORKSPACE, WorkspaceId("workspace-tool-executor"))
            assembly = ContextAssembly(
                assembly_id=ContextAssemblyId("tool-round-assembly"),
                query_id=ContextQueryId("tool-round-query"),
                scopes=(scope,),
                facts=(),
                snapshot_version="tool-round-snapshot",
                assembled_at=now,
                complete=True,
            )
            compilation_request = ContextCompilationRequest(
                assembly,
                ContextBudget(100, 20, 5),
                (ContextSegment(
                    "user-request", ContextLayer.TASK,
                    "Write the requested file.", required=True,
                ),),
            )
            compiled = ContextCompiler().compile(compilation_request, WordCounter())
            request = InferenceRequest(
                "inference-tool-round-1",
                model_id,
                compiled,
                20,
                required_capabilities=(
                    ModelCapability.TEXT_GENERATION, ModelCapability.TOOL_CALLING,
                ),
                tools=executor.snapshot.definitions,
            )
            proposal = ToolCallProposal(
                "call-native-tool-1",
                "workspace_write_v1",
                '{"path":"result.txt","content":"native round trip"}',
            )
            response = InferenceResponse(
                request_ref=request.request_ref,
                model_id=model_id,
                provider_request_ref="provider-native-tool-1",
                output_text="I will write the requested file.",
                finish_reason="tool_calls",
                usage=TokenUsageRecord(
                    provider_ref="model-provider",
                    model_ref="model-tool-model",
                    request_ref=request.request_ref,
                    input_tokens=compiled.input_tokens,
                    output_tokens=8,
                    total_tokens=compiled.input_tokens + 8,
                    source=TokenUsageSource.PROVIDER_REPORTED,
                    observed_at=now,
                ),
                received_at=now,
                tool_calls=(proposal,),
            )

            class _ModelProvider:
                provider_ref = "model-provider"

                def generate(self, descriptor, inference_request):
                    if inference_request.tool_history:
                        return InferenceResponse(
                            request_ref=inference_request.request_ref,
                            model_id=model_id,
                            provider_request_ref="provider-native-tool-2",
                            output_text="The requested file was written successfully.",
                            finish_reason="stop",
                            usage=TokenUsageRecord(
                                provider_ref="model-provider",
                                model_ref="model-tool-model",
                                request_ref=inference_request.request_ref,
                                input_tokens=inference_request.context.input_tokens,
                                output_tokens=7,
                                total_tokens=inference_request.context.input_tokens + 7,
                                source=TokenUsageSource.PROVIDER_REPORTED,
                                observed_at=now,
                            ),
                            received_at=now,
                        )
                    return response

            models = ModelRegistry()
            models.register(ModelDescriptor(
                model_id=model_id,
                provider_ref="model-provider",
                provider_model_ref="model-tool-model",
                context_window_tokens=100,
                max_output_tokens=20,
                tokenizer_id="tool-round-tokenizer",
                capabilities=(ModelCapability.TEXT_GENERATION, ModelCapability.TOOL_CALLING),
                input_modalities=(ModelModality.TEXT,),
                output_modalities=(ModelModality.TEXT,),
            ))
            providers = ProviderRegistry()
            providers.register(_ModelProvider())
            dispatcher = InferenceDispatcher(models, providers)
            coordinator = NativeToolCallCoordinator(executor, ContextCompiler())
            run_result = coordinator.run(
                dispatcher,
                request,
                compilation_request,
                WordCounter(),
                lambda _: context,
                request_ref_factory=lambda _previous, _index: "inference-tool-round-2",
            )
            completed_round = run_result.tool_rounds[0]
            followup = run_result.final_request
            self.assertEqual(run_result.final_response.output_text, "The requested file was written successfully.")
            self.assertEqual(len(run_result.tool_rounds), 1)
            self.assertEqual(completed_round.tool_results[0].call_id, proposal.call_id)
            self.assertEqual(completed_round.provider_request_ref, "provider-native-tool-1")
            self.assertIn("sha256:", completed_round.tool_results[0].output_json)
            self.assertEqual(len(followup.tool_history), 1)
            self.assertGreater(followup.context.supplemental_input_tokens, 0)
            self.assertNotIn(proposal.call_id, followup.context.text)
            self.assertEqual(provider.calls, 1)
            self.assertEqual(provider.effects, 1)
            repeated_response = replace(
                response,
                request_ref=followup.request_ref,
                usage=replace(response.usage, request_ref=followup.request_ref),
            )
            with self.assertRaisesRegex(ValueError, "reused a tool call ID"):
                coordinator.execute_response(
                    followup, repeated_response, lambda _: context,
                )
            self.assertEqual(provider.calls, 1)

            failed_proposal = ToolCallProposal(
                "call-native-tool-known-failure",
                "workspace_write_v1",
                '{"path":"result.txt","content":"known failure"}',
            )
            failed_response = InferenceResponse(
                request_ref=followup.request_ref,
                model_id=model_id,
                provider_request_ref="provider-native-tool-3",
                output_text="",
                finish_reason="tool_calls",
                usage=TokenUsageRecord(
                    provider_ref="model-provider",
                    model_ref="model-tool-model",
                    request_ref=followup.request_ref,
                    input_tokens=25,
                    output_tokens=0,
                    total_tokens=25,
                    source=TokenUsageSource.PROVIDER_REPORTED,
                    observed_at=now,
                ),
                received_at=now,
                tool_calls=(failed_proposal,),
            )

            def fail_known_operation(*args, **kwargs):
                raise ToolExecutionError(
                    OperationId.new(), OperationStatus.FAILED, "PermissionError",
                )

            executor.execute = fail_known_operation
            failed_round = coordinator.execute_response(
                followup, failed_response, lambda _: context,
            )
            self.assertEqual(
                failed_round.tool_results[0].status,
                ToolCallResultStatus.FAILED,
            )
            self.assertEqual(
                failed_round.tool_results[0].error_code,
                "PermissionError",
            )
            self.assertIsNone(failed_round.tool_results[0].result_ref)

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


    def test_typed_unknown_outcome_is_durable_and_idempotency_never_retries(self):
        class UnknownWriter(_WorkspaceWriter):
            def execute(self, invocation, *, before_side_effect, side_effect_guard):
                self.calls += 1
                before_side_effect()
                with side_effect_guard():
                    self.effects += 1
                    raise ToolExecutionOutcomeUnknown("browser_command_result_timeout")

        with tempfile.TemporaryDirectory() as temporary:
            provider = UnknownWriter()
            executor, provider, context, database = self._runtime(
                Path(temporary), provider,
            )
            proposal = ToolCallProposal(
                "call-tool-unknown", "workspace_write_v1",
                '{"path":"result.txt","content":"uncertain dispatch"}',
            )
            with self.assertRaises(ToolExecutionError) as raised:
                executor.execute(
                    proposal, context,
                    idempotency_key="task-tool-call-unknown",
                )
            self.assertEqual(raised.exception.status.value, "outcome_unknown")
            self.assertEqual(
                raised.exception.error_code, "browser_command_result_timeout",
            )
            with database.transaction() as unit:
                operation = unit.get_operation(raised.exception.operation_id)
            self.assertEqual(operation.status.value, "outcome_unknown")
            self.assertEqual(operation.error_code, "browser_command_result_timeout")
            self.assertEqual(provider.calls, 1)
            self.assertEqual(provider.effects, 1)

            with self.assertRaises(ToolExecutionError) as replay:
                executor.execute(
                    proposal, context,
                    idempotency_key="task-tool-call-unknown",
                )
            self.assertEqual(replay.exception.status.value, "outcome_unknown")
            self.assertEqual(replay.exception.operation_id, raised.exception.operation_id)
            self.assertEqual(provider.calls, 1)
            self.assertEqual(provider.effects, 1)

    def test_adapter_timeout_after_dispatch_is_unknown_and_never_replayed(self):
        class TimedOutWriter(_WorkspaceWriter):
            def execute(self, invocation, *, before_side_effect, side_effect_guard):
                self.calls += 1
                before_side_effect()
                with side_effect_guard():
                    self.effects += 1
                    raise TimeoutError("provider response timed out after dispatch")

        with tempfile.TemporaryDirectory() as temporary:
            provider = TimedOutWriter()
            executor, provider, context, database = self._runtime(
                Path(temporary), provider,
            )
            proposal = ToolCallProposal(
                "call-tool-timeout", "workspace_write_v1",
                '{"path":"result.txt","content":"dispatch may have completed"}',
            )
            with self.assertRaises(ToolExecutionError) as raised:
                executor.execute(
                    proposal, context, idempotency_key="task-tool-call-timeout",
                )
            self.assertEqual(raised.exception.status, OperationStatus.OUTCOME_UNKNOWN)
            self.assertEqual(raised.exception.error_code, "TimeoutError")
            with database.transaction() as unit:
                operation = unit.get_operation(raised.exception.operation_id)
            self.assertEqual(operation.status, OperationStatus.OUTCOME_UNKNOWN)
            self.assertEqual(provider.calls, 1)
            self.assertEqual(provider.effects, 1)

            plan = RecoveryPlanner().inspect(database, TaskId("task-tool-executor"))
            self.assertEqual(plan.disposition, RecoveryDisposition.RECONCILIATION_REQUIRED)
            self.assertEqual(plan.unresolved_operation_ids, (operation.operation_id,))

            with self.assertRaises(ToolExecutionError) as replay:
                executor.execute(
                    proposal, context, idempotency_key="task-tool-call-timeout",
                )
            self.assertEqual(replay.exception.status, OperationStatus.OUTCOME_UNKNOWN)
            self.assertEqual(replay.exception.operation_id, operation.operation_id)
            self.assertEqual(provider.calls, 1, "a timed-out side effect must never be replayed")
            self.assertEqual(provider.effects, 1, "a timed-out side effect must never be repeated")

    def test_provider_proven_not_dispatched_is_failed_not_outcome_unknown(self):
        class _NotDispatchedWriter(_WorkspaceWriter):
            def execute(self, invocation, *, before_side_effect, side_effect_guard):
                self.calls += 1
                raise ToolExecutionNotDispatched("browser_command_not_dispatched")

        with tempfile.TemporaryDirectory() as temporary:
            provider = _NotDispatchedWriter()
            executor, provider, context, database = self._runtime(Path(temporary), provider)
            proposal = ToolCallProposal(
                "call-tool-not-dispatched", "workspace_write_v1",
                '{"path":"result.txt","content":"must not be written"}',
            )
            with self.assertRaises(ToolExecutionError) as raised:
                executor.execute(proposal, context, idempotency_key="task-tool-not-dispatched")
            self.assertEqual(raised.exception.status.value, "failed")
            self.assertEqual(raised.exception.error_code, "browser_command_not_dispatched")
            with database.transaction() as unit:
                operation = unit.get_operation(raised.exception.operation_id)
            self.assertEqual(operation.status.value, "failed")
            self.assertEqual(provider.effects, 0)

    def test_pending_credential_is_rejected_before_provider_side_effect(self):
        with tempfile.TemporaryDirectory() as temporary:
            provider = _WorkspaceWriter()
            executor, provider, context, database = self._runtime(
                Path(temporary), provider,
            )
            with database.transaction() as unit:
                unit.set_credential_revocation_state(
                    context.principal.credential_ref,
                    "pending",
                    at=datetime.now(timezone.utc),
                )
            proposal = ToolCallProposal(
                "call-revoked-credential", "workspace_write_v1",
                '{"path":"result.txt","content":"must not dispatch"}',
            )
            with self.assertRaises(ToolExecutionError) as raised:
                executor.execute(
                    proposal, context, idempotency_key="task-revoked-credential",
                )
            self.assertEqual(raised.exception.status, OperationStatus.FAILED)
            self.assertEqual(raised.exception.error_code, "credential_revoked")
            self.assertEqual(provider.calls, 1)
            self.assertEqual(provider.effects, 0)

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
