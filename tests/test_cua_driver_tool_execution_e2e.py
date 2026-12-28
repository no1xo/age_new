"""CUA desktop vertical slice through ToolExecutor, PolicyRuntime and OperationJournal."""
from datetime import datetime, timezone
from hashlib import sha256
from importlib.util import find_spec
import json
import os
import sys
import tempfile
from pathlib import Path
import unittest

from tests.test_cua_driver_desktop_provider import _FakeRuntime

from age_new.mcp_client_runtime import MCPClientRuntime

from age_new.agent_runtime import AgentRuntime
from age_new.artifacts import LocalFilesystemArtifactStorage
from age_new.domain import (
    AcceptanceCriterion, AgentState, AttemptId, ConversationId,
    CriterionVerification, ExecutionSessionId, Task, TaskContract, TaskId,
    TaskState, TabId, VerificationStatus, WorkflowId, WorkspaceId,
)
from age_new.domain.contexts import ContextAssembly
from age_new.domain.graph import ScopeRef, ScopeType
from age_new.domain.ids import ContextAssemblyId, ContextQueryId, ModelId
from age_new.domain.events import DomainEvent
from age_new.domain.resource_leases import ResourceAccessMode, ResourceKind
from age_new.model_registry import (
    InferenceDispatcher, InferenceRequest, InferenceResponse, ModelCapability,
    ModelDescriptor, ModelModality, ModelRegistry, ProviderRegistry, ToolCallProposal,
)
from age_new.native_tool_calls import NativeToolCallCoordinator
from age_new.persistence import SQLiteDatabase
from age_new.persistence.operation_journal import OperationStatus
from age_new.persistence.recovery import RecoveryDisposition, RecoveryPlanner
from age_new.policy_runtime import PolicyPrincipal, PolicyRules, PolicyRuntime
from age_new.resource_lease_manager import ResourceLeaseManager, ResourceLeaseRequest
from age_new.task_assignment import TaskAssignmentService
from age_new.task_leases import TaskLeaseManager
from age_new.task_supervisor import TaskSupervisor
from age_new.context_compiler import (
    ContextBudget, ContextCompilationRequest, ContextCompiler, ContextLayer,
    ContextSegment, TokenCount,
)
from age_new.token_usage import TokenUsageRecord, TokenUsageSource
from age_new.tool_executor import (
    ToolExecutionContext, ToolExecutionError, ToolExecutor,
    ToolOperationNotReplayable,
)
from age_new.tool_registry import ToolRegistry
from age_new.cua_driver_desktop_provider import CuaDriverDesktopProvider


_CRASH_SUBPROCESS = object()


class _CrashOnClickRuntime:
    """Keep deterministic desktop setup, but route the ambiguous click to a real MCP child."""

    def __init__(self, command, args, env):
        self.fake = _FakeRuntime(command, args, env)
        self.calls = self.fake.calls
        self.next_results = self.fake.next_results
        self.crash_runtime = None

    def list_tools(self):
        return self.fake.list_tools()

    def call_tool(self, name, arguments, *, timeout_seconds=None, cancellation_check=None):
        if name == "click" and self.next_results.get(name) is _CRASH_SUBPROCESS:
            self.next_results.pop(name)
            self.calls.append((name, dict(arguments)))
            from mcp.client.stdio import StdioServerParameters

            fixture = Path(__file__).parent / "fixtures" / "mcp_crash_server.py"
            self.crash_runtime = MCPClientRuntime(
                StdioServerParameters(
                    command=sys.executable,
                    args=["-u", str(fixture)],
                ),
                read_timeout_seconds=5,
            )
            self.crash_runtime.list_tools()
            return self.crash_runtime.call_tool(
                name,
                arguments,
                timeout_seconds=timeout_seconds,
                cancellation_check=cancellation_check,
            )
        return self.fake.call_tool(
            name,
            arguments,
            timeout_seconds=timeout_seconds,
            cancellation_check=cancellation_check,
        )

    def close(self):
        if self.crash_runtime is not None:
            try:
                self.crash_runtime.close()
            except Exception:
                pass
        self.fake.close()


class _WordCounter:
    def count_tokens(self, text):
        return TokenCount(len(text.split()), "cua-native-fixture-tokenizer", True)


@unittest.skipUnless(find_spec("jsonschema") is not None, "install the optional tools extra")
@unittest.skipUnless(os.environ.get("AGE_NEW_RUN_TOOL_SCHEMA_TESTS") == "1", "run in the dedicated tools-extra CI job")
class CuaDriverToolExecutionE2ETests(unittest.TestCase):
    def test_desktop_actions_and_ambiguous_transport_are_journaled_without_replay(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            database = SQLiteDatabase(root / "cua-tool-e2e.sqlite3")
            database.initialize()
            workspace_id = WorkspaceId("workspace-cua-tool-e2e")
            task_id = TaskId("task-cua-tool-e2e")
            tab_id = TabId("tab-cua-tool-e2e")
            execution_id = ExecutionSessionId("session-cua-tool-e2e")
            now = datetime.now(timezone.utc)
            agent = AgentRuntime(database).ensure_primary_agent(
                workspace_id, tab_id, ConversationId("conversation-cua-tool-e2e"),
            )
            task = Task(
                TaskContract(
                    task_id=task_id,
                    workspace_id=workspace_id,
                    goal="Inspect and click one approved desktop window control",
                    scope="One allowlisted process, one exact native window and one accessibility element",
                    acceptance_criteria=(
                        AcceptanceCriterion(
                            "desktop-click-readback",
                            "A policy-approved click changes the independently read back window state",
                            ("operation-succeeded", "post-action-observation"),
                        ),
                    ),
                    permissions=("desktop.inspect", "desktop.click", "desktop.set_value", "desktop.press_key"),
                ),
                workflow_id=WorkflowId("workflow-cua-tool-e2e"),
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
                AttemptId("attempt-cua-tool-e2e"),
                execution_id,
                lease_ttl_seconds=180,
            )
            task_lease = assignment.lease.lease
            runtime_holder = {}

            def runtime_factory(command, args, env):
                runtime = _CrashOnClickRuntime(command, args, env)
                runtime_holder["runtime"] = runtime
                return runtime

            provider = CuaDriverDesktopProvider(
                allowed_executables=(sys.executable,),
                runtime_factory=runtime_factory,
                binary_path=sys.executable,
                expected_binary_sha256=sha256(Path(sys.executable).read_bytes()).hexdigest(),
            )
            provider._resolve_process_identity = lambda pid: (str(Path(sys.executable).resolve()), None, 1234.5)
            resource_manager = ResourceLeaseManager(database)
            acquired = []
            try:
                self.assertEqual(len(provider.discover_windows(1234)), 1)
                session_id = provider.open_session(
                    execution_id, pid=1234, window_id=7, session_id="c" * 32,
                )
                resource_id = provider.resource_id({"session_id": session_id})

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
                            execution_session_id=execution_id,
                        ),
                        expected_version=current.version,
                        lease_id=task_lease.lease_id,
                        fencing_token=task_lease.fencing_token,
                        lease_now=datetime.now(timezone.utc),
                    )

                registry = ToolRegistry()
                provider.register_tools(registry)
                snapshot = registry.freeze()
                capabilities = frozenset({
                    "desktop.inspect", "desktop.click", "desktop.set_value", "desktop.press_key",
                })
                principal = PolicyPrincipal(
                    principal_id="cua-tool-e2e-principal",
                    workspace_id=str(workspace_id),
                    capabilities=capabilities,
                    resource_scopes=frozenset({f"workspace:{workspace_id}"}),
                )
                active_resource = {"lease_id": None}
                approved_actions = set()

                def verify_approval(reference, request):
                    return (
                        reference == "test-approval:" + request.arguments_sha256
                        and (request.action, request.arguments_sha256) in approved_actions
                        and request.capability in {"desktop.click", "desktop.set_value", "desktop.press_key"}
                        and request.resource_lease_id == active_resource["lease_id"]
                    )

                policy = PolicyRuntime(
                    PolicyRules(
                        policy_version="cua-tool-e2e-policy-v1",
                        allowed_capabilities=capabilities,
                        allowed_origins=frozenset(),
                        max_observation_age_seconds=30,
                        max_decision_age_seconds=10,
                    ),
                    approval_verifier=verify_approval,
                )
                artifact_storage = LocalFilesystemArtifactStorage(
                    root / "cua-tool-results", max_bytes=1_000_000,
                )
                executor = ToolExecutor(
                    snapshot, policy, TaskLeaseManager(database),
                    resource_manager, database, artifact_storage,
                )

                def acquire(mode):
                    record = resource_manager.acquire(
                        task_id,
                        agent.agent.contract.agent_id,
                        task_lease.attempt_id,
                        task_lease.execution_session_id,
                        task_lease.lease_id,
                        task_lease.fencing_token,
                        ResourceLeaseRequest(resource_id, ResourceKind.DESKTOP, mode),
                        ttl_seconds=120,
                    )
                    acquired.append(record)
                    active_resource["lease_id"] = str(record.lease.lease_id)
                    return record

                def proposal(call_id, name, arguments):
                    return ToolCallProposal(
                        call_id, name,
                        json.dumps(arguments, sort_keys=True, separators=(",", ":")),
                    )

                read_lease = acquire(ResourceAccessMode.SHARED_READ)
                inspect_context = ToolExecutionContext(
                    principal=principal,
                    task_lease_id=task_lease.lease_id,
                    task_fencing_token=task_lease.fencing_token,
                    resource_lease_id=read_lease.lease.lease_id,
                    resource_fencing_token=read_lease.lease.fencing_token,
                )
                inspected = executor.execute(
                    proposal("cua-e2e-inspect", "desktop_inspect_v1", {"session_id": session_id}),
                    inspect_context,
                    idempotency_key="cua-e2e-inspect",
                )
                self.assertEqual(inspected.status, OperationStatus.SUCCEEDED)
                observation = inspected.result
                target = next(item for item in observation["elements"] if item["label"] == "Increment")
                self.assertEqual(target["target_ref"], "slot-1")
                resource_manager.release(read_lease.lease.lease_id, read_lease.lease.fencing_token)

                write_lease = acquire(ResourceAccessMode.EXCLUSIVE)
                click_arguments = {
                    "session_id": session_id,
                    "expected_revision": observation["revision"],
                    "expected_snapshot_hash": observation["snapshot_hash"],
                    "target_ref": target["target_ref"],
                }
                click_proposal = proposal("cua-e2e-click", "desktop_click_v1", click_arguments)
                click_digest = snapshot.arguments_sha256(click_proposal)
                approved_actions.add(("click", click_digest))
                click_context = ToolExecutionContext(
                    principal=principal,
                    task_lease_id=task_lease.lease_id,
                    task_fencing_token=task_lease.fencing_token,
                    resource_lease_id=write_lease.lease.lease_id,
                    resource_fencing_token=write_lease.lease.fencing_token,
                    approval_reference="test-approval:" + click_digest,
                    observation_id=observation["observation_id"],
                    observation_version=observation["revision"],
                    observed_at=datetime.fromisoformat(observation["observed_at"]),
                )
                clicked = executor.execute(
                    click_proposal, click_context, idempotency_key="cua-e2e-click",
                )
                self.assertEqual(clicked.status, OperationStatus.SUCCEEDED)
                self.assertTrue(clicked.result["verified_change"], clicked.result)
                self.assertTrue(
                    any(item["label"] == "Count: 1" for item in clicked.result["observation"]["elements"]),
                    clicked.result["observation"]["elements"],
                )
                self.assertTrue(
                    any(item["label"] == "Count: 1" for item in clicked.result["observation"]["observations"]),
                    clicked.result["observation"]["observations"],
                )
                self.assertEqual(
                    sum(name == "click" for name, _ in runtime_holder["runtime"].calls),
                    1,
                )

                latest = clicked.result["observation"]
                search_target = next(item for item in latest["elements"] if item["label"] == "Search")
                typed_value = "search-query-42"
                set_value_arguments = {
                    "session_id": session_id,
                    "expected_revision": latest["revision"],
                    "expected_snapshot_hash": latest["snapshot_hash"],
                    "target_ref": search_target["target_ref"],
                    "value": typed_value,
                }
                set_value_proposal = proposal(
                    "cua-e2e-set-value", "desktop_set_value_v1", set_value_arguments,
                )
                set_value_digest = snapshot.arguments_sha256(set_value_proposal)
                approved_actions.add(("set_value", set_value_digest))
                set_value_context = ToolExecutionContext(
                    principal=principal,
                    task_lease_id=task_lease.lease_id,
                    task_fencing_token=task_lease.fencing_token,
                    resource_lease_id=write_lease.lease.lease_id,
                    resource_fencing_token=write_lease.lease.fencing_token,
                    approval_reference="test-approval:" + set_value_digest,
                    observation_id=latest["observation_id"],
                    observation_version=latest["revision"],
                    observed_at=datetime.fromisoformat(latest["observed_at"]),
                )
                set_value_result = executor.execute(
                    set_value_proposal, set_value_context, idempotency_key="cua-e2e-set-value",
                )
                self.assertEqual(set_value_result.status, OperationStatus.SUCCEEDED)
                self.assertTrue(set_value_result.result["verified_value"])
                self.assertNotIn(typed_value, json.dumps(set_value_result.result))
                redacted_field = next(
                    item for item in set_value_result.result["observation"]["elements"]
                    if item["label"] == "Search"
                )
                self.assertEqual(redacted_field["value"], "[REDACTED]")

                latest = set_value_result.result["observation"]
                press_key_arguments = {
                    "session_id": session_id,
                    "expected_revision": latest["revision"],
                    "expected_snapshot_hash": latest["snapshot_hash"],
                    "target_ref": redacted_field["target_ref"],
                    "key": "enter",
                    "modifiers": ["primary"],
                }
                press_key_proposal = proposal(
                    "cua-e2e-press-key", "desktop_press_key_v1", press_key_arguments,
                )
                press_key_digest = snapshot.arguments_sha256(press_key_proposal)
                approved_actions.add(("press_key", press_key_digest))
                press_key_context = ToolExecutionContext(
                    principal=principal,
                    task_lease_id=task_lease.lease_id,
                    task_fencing_token=task_lease.fencing_token,
                    resource_lease_id=write_lease.lease.lease_id,
                    resource_fencing_token=write_lease.lease.fencing_token,
                    approval_reference="test-approval:" + press_key_digest,
                    observation_id=latest["observation_id"],
                    observation_version=latest["revision"],
                    observed_at=datetime.fromisoformat(latest["observed_at"]),
                )
                pressed = executor.execute(
                    press_key_proposal, press_key_context, idempotency_key="cua-e2e-press-key",
                )
                self.assertEqual(pressed.status, OperationStatus.SUCCEEDED)
                self.assertEqual(pressed.result["driver_effect"], "confirmed")
                self.assertEqual(
                    sum(name == "set_value" for name, _ in runtime_holder["runtime"].calls),
                    1,
                )
                self.assertEqual(
                    sum(name == "press_key" for name, _ in runtime_holder["runtime"].calls),
                    1,
                )

                # Cancellation after the fresh pre-action observation but before dispatch
                # is a definite no-op: the provider must not send a click and the
                # failed operation must remain non-replayable.
                latest = pressed.result["observation"]
                cancel_target = next(
                    item for item in latest["elements"] if item["label"] == "Increment"
                )
                cancel_arguments = {
                    "session_id": session_id,
                    "expected_revision": latest["revision"],
                    "expected_snapshot_hash": latest["snapshot_hash"],
                    "target_ref": cancel_target["target_ref"],
                }
                cancel_proposal = proposal(
                    "cua-e2e-cancelled-click", "desktop_click_v1", cancel_arguments,
                )
                cancel_digest = snapshot.arguments_sha256(cancel_proposal)
                approved_actions.add(("click", cancel_digest))
                cancellation_checks = {"count": 0}

                def cancel_before_dispatch():
                    cancellation_checks["count"] += 1
                    return cancellation_checks["count"] >= 5

                cancel_context = ToolExecutionContext(
                    principal=principal,
                    task_lease_id=task_lease.lease_id,
                    task_fencing_token=task_lease.fencing_token,
                    resource_lease_id=write_lease.lease.lease_id,
                    resource_fencing_token=write_lease.lease.fencing_token,
                    approval_reference="test-approval:" + cancel_digest,
                    observation_id=latest["observation_id"],
                    observation_version=latest["revision"],
                    observed_at=datetime.fromisoformat(latest["observed_at"]),
                    cancellation_check=cancel_before_dispatch,
                )
                with self.assertRaises(ToolExecutionError) as cancelled_error:
                    executor.execute(
                        cancel_proposal,
                        cancel_context,
                        idempotency_key="cua-e2e-cancelled-click",
                    )
                self.assertEqual(cancelled_error.exception.status, OperationStatus.FAILED)
                self.assertEqual(
                    cancelled_error.exception.error_code,
                    "cua_click_cancelled_before_dispatch",
                )
                self.assertEqual(
                    sum(name == "click" for name, _ in runtime_holder["runtime"].calls),
                    1,
                    "cancelled click must not reach the CUA runtime",
                )
                with self.assertRaises(ToolOperationNotReplayable):
                    executor.execute(
                        cancel_proposal,
                        cancel_context,
                        idempotency_key="cua-e2e-cancelled-click",
                    )
                self.assertEqual(
                    sum(name == "click" for name, _ in runtime_holder["runtime"].calls),
                    1,
                    "duplicate cancelled operation must not dispatch",
                )

                # A timed-out CUA click may have reached the desktop. The provider
                # invalidates its shared MCP process sessions; ToolExecutor persists
                # OUTCOME_UNKNOWN and duplicate delivery must not dispatch again.
                latest = pressed.result["observation"]
                increment_target = next(
                    item for item in latest["elements"] if item["label"] == "Increment"
                )
                ambiguous_arguments = {
                    "session_id": session_id,
                    "expected_revision": latest["revision"],
                    "expected_snapshot_hash": latest["snapshot_hash"],
                    "target_ref": increment_target["target_ref"],
                }
                ambiguous_proposal = proposal(
                    "cua-e2e-ambiguous-click",
                    "desktop_click_v1",
                    ambiguous_arguments,
                )
                ambiguous_digest = snapshot.arguments_sha256(ambiguous_proposal)
                approved_actions.add(("click", ambiguous_digest))
                ambiguous_context = ToolExecutionContext(
                    principal=principal,
                    task_lease_id=task_lease.lease_id,
                    task_fencing_token=task_lease.fencing_token,
                    resource_lease_id=write_lease.lease.lease_id,
                    resource_fencing_token=write_lease.lease.fencing_token,
                    approval_reference="test-approval:" + ambiguous_digest,
                    observation_id=latest["observation_id"],
                    observation_version=latest["revision"],
                    observed_at=datetime.fromisoformat(latest["observed_at"]),
                )
                runtime_holder["runtime"].next_results["click"] = _CRASH_SUBPROCESS
                with self.assertRaises(ToolExecutionError) as unknown_error:
                    executor.execute(
                        ambiguous_proposal,
                        ambiguous_context,
                        idempotency_key="cua-e2e-ambiguous-click",
                    )
                self.assertEqual(
                    unknown_error.exception.status,
                    OperationStatus.OUTCOME_UNKNOWN,
                )
                self.assertTrue(provider._failed)
                self.assertTrue(provider._sessions[session_id].closed)
                click_dispatches = sum(
                    name == "click" for name, _ in runtime_holder["runtime"].calls
                )
                self.assertEqual(click_dispatches, 2)
                with self.assertRaises(ToolOperationNotReplayable):
                    executor.execute(
                        ambiguous_proposal,
                        ambiguous_context,
                        idempotency_key="cua-e2e-ambiguous-click",
                    )
                self.assertEqual(
                    sum(name == "click" for name, _ in runtime_holder["runtime"].calls),
                    click_dispatches,
                )
                recovery_plan = RecoveryPlanner().inspect(database, task_id)
                self.assertEqual(
                    recovery_plan.disposition,
                    RecoveryDisposition.RECONCILIATION_REQUIRED,
                )
                self.assertEqual(len(recovery_plan.unresolved_operation_ids), 1)

                with database.transaction() as unit:
                    operations = unit.list_task_operations(task_id)
                    envelope_operations = {
                        key: next(item for item in operations if item.idempotency_key == key)
                        for key in ("cua-e2e-click", "cua-e2e-set-value", "cua-e2e-press-key")
                    }
                    execution_envelopes = {
                        key: unit.get_operation_execution_envelope(operation.operation_id)
                        for key, operation in envelope_operations.items()
                    }
                self.assertEqual(len(operations), 6)
                self.assertEqual(
                    sum(item.status is OperationStatus.SUCCEEDED for item in operations),
                    4,
                )
                self.assertEqual(
                    sum(item.status is OperationStatus.FAILED for item in operations),
                    1,
                )
                self.assertEqual(
                    sum(item.status is OperationStatus.OUTCOME_UNKNOWN for item in operations),
                    1,
                )

                expected_envelopes = (
                    ("cua-e2e-click", "desktop_click_v1", "desktop.click", "click", click_digest, click_context),
                    ("cua-e2e-set-value", "desktop_set_value_v1", "desktop.set_value", "set_value", set_value_digest, set_value_context),
                    ("cua-e2e-press-key", "desktop_press_key_v1", "desktop.press_key", "press_key", press_key_digest, press_key_context),
                )
                for key, tool_name, capability, action, digest, context in expected_envelopes:
                    operation = envelope_operations[key]
                    execution_envelope = execution_envelopes[key]
                    self.assertIsNotNone(execution_envelope)
                    self.assertEqual(execution_envelope.operation, operation)
                    self.assertLessEqual(execution_envelope.event_sequence, operation.last_event_sequence)
                    envelope = execution_envelope.payload
                    registration = snapshot.resolve_tool(tool_name)
                    self.assertEqual(envelope["arguments_sha256"], operation.request_hash)
                    self.assertEqual(envelope["provider_ref"], registration.provider_ref)
                    self.assertEqual(envelope["provider_config_digest"], registration.provider_config_digest)
                    self.assertEqual(envelope["capability"], capability)
                    self.assertEqual(envelope["action"], action)
                    self.assertEqual(envelope["resource_id"], str(resource_id))
                    self.assertEqual(envelope["resource_kind"], ResourceKind.DESKTOP.value)
                    self.assertEqual(envelope["resource_lease_id"], str(write_lease.lease.lease_id))
                    self.assertEqual(envelope["resource_fencing_token"], write_lease.lease.fencing_token)
                    self.assertEqual(envelope["observation_id"], context.observation_id)
                    self.assertEqual(envelope["observation_version"], context.observation_version)
                    self.assertEqual(
                        envelope["approval_reference_sha256"],
                        sha256(context.approval_reference.encode("utf-8")).hexdigest(),
                    )
                    self.assertNotIn("approval_reference", envelope)
                    self.assertNotIn("target_ref", envelope)
                    self.assertNotIn("session_id", envelope)
                    self.assertNotIn("value", envelope)
                    self.assertNotIn("key", envelope)
            finally:
                for record in reversed(acquired):
                    resource_manager.release(record.lease.lease_id, record.lease.fencing_token)
                provider.close()


    def test_model_coordinator_routes_cua_inspect_and_click_through_policy_and_task_lifecycle(self):
        """A model proposal reaches CUA only through the canonical native coordinator."""
        capabilities = frozenset({"desktop.inspect", "desktop.click"})
        now = datetime.now(timezone.utc)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            database = SQLiteDatabase(root / "cua-native-model-e2e.sqlite3")
            database.initialize()
            workspace_id = WorkspaceId("workspace-cua-native-model")
            task_id = TaskId("task-cua-native-model")
            tab_id = TabId("tab-cua-native-model")
            execution_id = ExecutionSessionId("session-cua-native-model")
            agent = AgentRuntime(database).ensure_primary_agent(
                workspace_id, tab_id, ConversationId("conversation-cua-native-model"),
            )
            task = Task(
                TaskContract(
                    task_id=task_id,
                    workspace_id=workspace_id,
                    goal="Inspect one allowlisted desktop window and click its approved control",
                    scope="One allowlisted process, one exact native window and one accessibility element",
                    acceptance_criteria=(AcceptanceCriterion(
                        "desktop-click-readback",
                        "The approved click changes the independently read-back window state",
                        ("operation-succeeded", "post-action-observation"),
                    ),),
                    permissions=tuple(sorted(capabilities)),
                ),
                workflow_id=WorkflowId("workflow-cua-native-model"),
                created_at=now,
                updated_at=now,
            )
            with database.transaction() as unit:
                unit.create_task(
                    task,
                    DomainEvent.now(
                        event_type="task.created", sequence=1,
                        payload={"state": task.state.value},
                        workspace_id=workspace_id, task_id=task_id,
                    ),
                )
                current = unit.get_task(task_id)
                planned = current.task.transition(TaskState.PLANNED, at=now)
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
                ready = current.task.transition(TaskState.READY, at=now)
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
                task_id, agent.agent.contract.agent_id,
                AttemptId("attempt-cua-native-model"), execution_id,
                lease_ttl_seconds=180,
            )
            task_lease = assignment.lease.lease
            runtime_holder = {}

            def runtime_factory(command, args, env):
                runtime = _FakeRuntime(command, args, env)
                runtime_holder["runtime"] = runtime
                return runtime

            provider = CuaDriverDesktopProvider(
                allowed_executables=(sys.executable,),
                runtime_factory=runtime_factory,
                binary_path=sys.executable,
                expected_binary_sha256=sha256(Path(sys.executable).read_bytes()).hexdigest(),
            )
            provider._resolve_process_identity = lambda pid: (
                str(Path(sys.executable).resolve()), None, 1234.5,
            )
            resource_manager = ResourceLeaseManager(database)
            acquired = []
            active_resource = {"record": None}
            observed = {}
            approved_actions = set()
            try:
                self.assertEqual(len(provider.discover_windows(1234)), 1)
                session_id = provider.open_session(
                    execution_id, pid=1234, window_id=7, session_id="d" * 32,
                )
                resource_id = provider.resource_id({"session_id": session_id})
                self.assertIs(provider.resource_kind, ResourceKind.DESKTOP)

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
                            execution_session_id=execution_id,
                        ),
                        expected_version=current.version,
                        lease_id=task_lease.lease_id,
                        fencing_token=task_lease.fencing_token,
                        lease_now=datetime.now(timezone.utc),
                    )

                registry = ToolRegistry()
                provider.register_tools(registry)
                snapshot = registry.freeze()
                principal = PolicyPrincipal(
                    principal_id="cua-native-model-principal",
                    workspace_id=str(workspace_id),
                    capabilities=capabilities,
                    resource_scopes=frozenset({f"workspace:{workspace_id}"}),
                )

                def verify_approval(reference, request):
                    return (
                        reference == "test-approval:" + request.arguments_sha256
                        and (request.action, request.arguments_sha256) in approved_actions
                        and request.capability == "desktop.click"
                        and active_resource["record"] is not None
                        and request.resource_lease_id == str(active_resource["record"].lease.lease_id)
                    )

                policy = PolicyRuntime(
                    PolicyRules(
                        policy_version="cua-native-model-policy-v1",
                        allowed_capabilities=capabilities,
                        allowed_origins=frozenset(),
                        max_observation_age_seconds=30,
                        max_decision_age_seconds=10,
                    ),
                    approval_verifier=verify_approval,
                )
                executor = ToolExecutor(
                    snapshot, policy, TaskLeaseManager(database),
                    resource_manager, database,
                    LocalFilesystemArtifactStorage(root / "artifacts", max_bytes=1_000_000),
                )

                def acquire_resource(mode):
                    record = resource_manager.acquire(
                        task_id,
                        agent.agent.contract.agent_id,
                        task_lease.attempt_id,
                        task_lease.execution_session_id,
                        task_lease.lease_id,
                        task_lease.fencing_token,
                        ResourceLeaseRequest(resource_id, provider.resource_kind, mode),
                        ttl_seconds=120,
                    )
                    acquired.append(record)
                    active_resource["record"] = record
                    return record

                def context_resolver(proposal):
                    arguments = json.loads(proposal.arguments_json)
                    if proposal.name == "desktop_inspect_v1":
                        record = acquire_resource(ResourceAccessMode.SHARED_READ)
                        return ToolExecutionContext(
                            principal=principal,
                            task_lease_id=task_lease.lease_id,
                            task_fencing_token=task_lease.fencing_token,
                            resource_lease_id=record.lease.lease_id,
                            resource_fencing_token=record.lease.fencing_token,
                        )
                    if proposal.name != "desktop_click_v1":
                        raise AssertionError("unexpected model-proposed CUA tool: " + proposal.name)
                    previous = active_resource["record"]
                    if previous is None or previous.lease.access_mode is not ResourceAccessMode.SHARED_READ:
                        raise AssertionError("CUA click must replace the inspection read lease")
                    resource_manager.release(previous.lease.lease_id, previous.lease.fencing_token)
                    record = acquire_resource(ResourceAccessMode.EXCLUSIVE)
                    observation = observed.get("value")
                    if not isinstance(observation, dict):
                        raise AssertionError("model did not receive the inspection result")
                    target = next(item for item in observation["elements"] if item["label"] == "Increment")
                    expected = {
                        "session_id": session_id,
                        "expected_revision": observation["revision"],
                        "expected_snapshot_hash": observation["snapshot_hash"],
                        "target_ref": target["target_ref"],
                    }
                    if arguments != expected:
                        raise AssertionError("model click proposal is not bound to the inspected target")
                    digest = snapshot.arguments_sha256(proposal)
                    # This exact digest represents the test's pre-authorized action;
                    # the model itself never supplies or creates approval authority.
                    approved_actions.add(("click", digest))
                    return ToolExecutionContext(
                        principal=principal,
                        task_lease_id=task_lease.lease_id,
                        task_fencing_token=task_lease.fencing_token,
                        resource_lease_id=record.lease.lease_id,
                        resource_fencing_token=record.lease.fencing_token,
                        approval_reference="test-approval:" + digest,
                        observation_id=observation["observation_id"],
                        observation_version=observation["revision"],
                        observed_at=datetime.fromisoformat(observation["observed_at"]),
                    )

                model_id = ModelId("cua-native-model-fixture")
                descriptor = ModelDescriptor(
                    model_id=model_id,
                    provider_ref="cua-deterministic-model",
                    provider_model_ref="cua-fixture-model",
                    context_window_tokens=2048,
                    max_output_tokens=128,
                    tokenizer_id="cua-native-fixture-tokenizer",
                    capabilities=(ModelCapability.TEXT_GENERATION, ModelCapability.TOOL_CALLING),
                    input_modalities=(ModelModality.TEXT,),
                    output_modalities=(ModelModality.TEXT,),
                )

                class LocalModelFixture:
                    provider_ref = "cua-deterministic-model"

                    def __init__(self):
                        self.calls = []

                    def generate(self, selected_model, request):
                        self.calls.append(request.request_ref)
                        tool_calls = ()
                        text = "The approved desktop action was independently verified."
                        finish_reason = "stop"
                        if not request.tool_history:
                            tool_calls = (ToolCallProposal(
                                "cua-model-inspect",
                                "desktop_inspect_v1",
                                json.dumps({"session_id": session_id}, sort_keys=True, separators=(",", ":")),
                            ),)
                            text = "Inspect the approved desktop window."
                            finish_reason = "tool_calls"
                        elif len(request.tool_history) == 1:
                            previous = request.tool_history[-1].tool_results[0]
                            payload = json.loads(previous.output_json)
                            observation = payload.get("result")
                            if not isinstance(observation, dict):
                                raise RuntimeError("model_fixture_inspection_result_missing")
                            observed["value"] = observation
                            target = next(item for item in observation["elements"] if item["label"] == "Increment")
                            arguments = {
                                "session_id": session_id,
                                "expected_revision": observation["revision"],
                                "expected_snapshot_hash": observation["snapshot_hash"],
                                "target_ref": target["target_ref"],
                            }
                            tool_calls = (ToolCallProposal(
                                "cua-model-click",
                                "desktop_click_v1",
                                json.dumps(arguments, sort_keys=True, separators=(",", ":")),
                            ),)
                            text = "Click the approved control from the fresh inspection."
                            finish_reason = "tool_calls"
                        usage = TokenUsageRecord(
                            provider_ref=self.provider_ref,
                            model_ref=selected_model.provider_model_ref,
                            request_ref=request.request_ref,
                            input_tokens=request.context.input_tokens,
                            output_tokens=12,
                            total_tokens=request.context.input_tokens + 12,
                            source=TokenUsageSource.PROVIDER_REPORTED,
                            observed_at=datetime.now(timezone.utc),
                        )
                        return InferenceResponse(
                            request_ref=request.request_ref,
                            model_id=selected_model.model_id,
                            provider_request_ref=f"cua-model-fixture-{len(self.calls)}",
                            output_text=text,
                            finish_reason=finish_reason,
                            usage=usage,
                            received_at=datetime.now(timezone.utc),
                            tool_calls=tool_calls,
                        )

                local_model = LocalModelFixture()
                models = ModelRegistry()
                models.register(descriptor)
                providers = ProviderRegistry()
                providers.register(local_model)
                dispatcher = InferenceDispatcher(models, providers)
                scope = ScopeRef(ScopeType.WORKSPACE, workspace_id)
                assembly = ContextAssembly(
                    assembly_id=ContextAssemblyId("cua-native-model-assembly"),
                    query_id=ContextQueryId("cua-native-model-query"),
                    scopes=(scope,), facts=(),
                    snapshot_version="cua-native-model-snapshot",
                    assembled_at=now, complete=True,
                )
                compilation_request = ContextCompilationRequest(
                    assembly,
                    ContextBudget(2048, 128, 16),
                    (ContextSegment(
                        "task-goal", ContextLayer.TASK,
                        "Inspect one allowlisted desktop window, then perform the explicitly approved click and verify a fresh observation.",
                        required=True,
                    ),),
                )
                counter = _WordCounter()
                compiler = ContextCompiler()
                request = InferenceRequest(
                    request_ref="cua-native-model-request",
                    model_id=model_id,
                    context=compiler.compile(compilation_request, counter),
                    max_output_tokens=128,
                    required_capabilities=(ModelCapability.TEXT_GENERATION, ModelCapability.TOOL_CALLING),
                    tools=snapshot.definitions,
                )
                coordinator = NativeToolCallCoordinator(
                    executor, compiler, max_calls_per_response=1,
                    max_rounds=2, max_total_calls=2,
                )
                run = coordinator.run(
                    dispatcher, request, compilation_request, counter,
                    context_resolver,
                    request_ref_factory=lambda _previous, index: f"cua-native-model-followup-{index}",
                )

                self.assertEqual(len(local_model.calls), 3)
                self.assertEqual(len(run.tool_rounds), 2)
                self.assertEqual(
                    [item.tool_calls[0].name for item in run.tool_rounds],
                    ["desktop_inspect_v1", "desktop_click_v1"],
                )
                self.assertTrue(all(
                    item.tool_results[0].status.value == "succeeded"
                    for item in run.tool_rounds
                ))
                self.assertEqual(
                    run.final_response.output_text,
                    "The approved desktop action was independently verified.",
                )
                self.assertEqual(len(run.final_request.tool_history), 2)

                click_payload = json.loads(run.tool_rounds[1].tool_results[0].output_json)
                click_result = click_payload["result"]
                self.assertTrue(click_result["verified_change"], click_result)
                self.assertTrue(any(
                    item["label"] == "Count: 1"
                    for item in click_result["observation"]["elements"]
                ))
                self.assertEqual(
                    sum(name == "click" for name, _ in runtime_holder["runtime"].calls),
                    1,
                )

                with database.transaction() as unit:
                    operations = unit.list_task_operations(task_id)
                    final_resource = unit.get_resource_lease(active_resource["record"].lease.lease_id)
                self.assertEqual(len(operations), 2)
                self.assertTrue(all(item.status is OperationStatus.SUCCEEDED for item in operations))
                self.assertTrue(all(item.policy_decision_ref for item in operations))
                click_operation = operations[-1]
                verification = CriterionVerification(
                    "desktop-click-readback",
                    VerificationStatus.PASSED,
                    (
                        f"operation:{click_operation.operation_id}",
                        f"observation:{click_result['observation']['observation_id']}",
                    ),
                    "independent-cua-e2e-verifier",
                    datetime.now(timezone.utc),
                )
                finished_at = datetime.now(timezone.utc)
                with database.transaction() as unit:
                    current = unit.get_task(task_id)
                    verified = current.task.with_verification(verification)
                    verified = verified.reconcile_side_effects()
                    succeeded = verified.transition(TaskState.SUCCEEDED, at=finished_at)
                    terminal_event = DomainEvent.now(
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
                        execution_session_id=execution_id,
                    )
                    unit.update_task(
                        succeeded,
                        terminal_event,
                        expected_version=current.version,
                        lease_id=task_lease.lease_id,
                        fencing_token=task_lease.fencing_token,
                        lease_now=finished_at,
                    )
                released = TaskLeaseManager(database).release(
                    task_lease.lease_id, task_lease.fencing_token,
                )
                self.assertEqual(released.lease.status.value, "revoked")
                supervisor = TaskSupervisor(database)
                terminal = supervisor.handle_event(terminal_event.event_id)
                duplicate = supervisor.handle_event(terminal_event.event_id)
                self.assertEqual(terminal.decision.action.value, "terminal")
                self.assertFalse(terminal.duplicate)
                self.assertTrue(duplicate.duplicate)

                with database.transaction() as unit:
                    final_task = unit.get_task(task_id)
                    final_agent = unit.get_agent(agent.agent.contract.agent_id)
                    final_task_lease = unit.get_task_lease(task_lease.lease_id)
                    final_resource = unit.get_resource_lease(active_resource["record"].lease.lease_id)
                self.assertEqual(final_task.task.state, TaskState.SUCCEEDED)
                self.assertEqual(final_task.task.verification_status, VerificationStatus.PASSED)
                self.assertTrue(final_task.task.side_effects_reconciled)
                self.assertEqual(final_agent.agent.state, AgentState.DORMANT)
                self.assertEqual(final_task_lease.lease.status.value, "revoked")
                self.assertEqual(final_resource.lease.status.value, "revoked")
                self.assertEqual(final_resource.lease.resource_id, resource_id)
                self.assertEqual(final_resource.lease.resource_kind, ResourceKind.DESKTOP)
            finally:
                for record in reversed(acquired):
                    resource_manager.release(record.lease.lease_id, record.lease.fencing_token)
                provider.close()


if __name__ == "__main__":
    unittest.main()
