"""CUA desktop vertical slice through ToolExecutor, PolicyRuntime and OperationJournal."""
from datetime import datetime, timezone
from hashlib import sha256
from importlib.util import find_spec
import json
import os
from hashlib import sha256
import sys
import tempfile
from pathlib import Path
import unittest

from tests.test_cua_driver_desktop_provider import _FakeRuntime

from age_new.agent_runtime import AgentRuntime
from age_new.artifacts import LocalFilesystemArtifactStorage
from age_new.domain import (
    AcceptanceCriterion, AttemptId, ConversationId, ExecutionSessionId,
    Task, TaskContract, TaskId, TaskState, TabId, WorkflowId, WorkspaceId,
)
from age_new.domain.events import DomainEvent
from age_new.domain.resource_leases import ResourceAccessMode, ResourceKind
from age_new.model_registry import ToolCallProposal
from age_new.persistence import SQLiteDatabase
from age_new.persistence.operation_journal import OperationStatus
from age_new.policy_runtime import PolicyPrincipal, PolicyRules, PolicyRuntime
from age_new.resource_lease_manager import ResourceLeaseManager, ResourceLeaseRequest
from age_new.task_assignment import TaskAssignmentService
from age_new.task_leases import TaskLeaseManager
from age_new.tool_executor import ToolExecutionContext, ToolExecutor
from age_new.tool_registry import ToolRegistry
from age_new.cua_driver_desktop_provider import CuaDriverDesktopProvider


@unittest.skipUnless(find_spec("jsonschema") is not None, "install the optional tools extra")
@unittest.skipUnless(os.environ.get("AGE_NEW_RUN_TOOL_SCHEMA_TESTS") == "1", "run in the dedicated tools-extra CI job")
class CuaDriverToolExecutionE2ETests(unittest.TestCase):
    def test_inspect_and_approved_click_run_through_policy_fencing_and_journal(self):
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
                runtime = _FakeRuntime(command, args, env)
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
                original_provider_execute = provider.execute
                provider_errors = []
                def traced_provider_execute(invocation, **kwargs):
                    try:
                        return original_provider_execute(invocation, **kwargs)
                    except Exception as error:
                        provider_errors.append((type(error).__name__, str(error)))
                        raise
                provider.execute = traced_provider_execute
                try:
                    pressed = executor.execute(
                        press_key_proposal, press_key_context, idempotency_key="cua-e2e-press-key",
                    )
                except Exception as error:
                    self.fail(
                        "press_key ToolExecutor failure: "
                        + str(getattr(error, "error_code", type(error).__name__))
                        + "; provider_errors=" + repr(provider_errors)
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
                self.assertEqual(len(operations), 4)
                self.assertTrue(all(item.status is OperationStatus.SUCCEEDED for item in operations))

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


if __name__ == "__main__":
    unittest.main()
