"""Real Cua Driver clicks through ToolExecutor, PolicyRuntime and the durable journal."""
from datetime import datetime, timezone
from importlib.util import find_spec
import json
import os
import platform
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from age_new.agent_runtime import AgentRuntime
from age_new.cua_driver_desktop_provider import CuaDriverDesktopProvider
from age_new.domain import (
    AcceptanceCriterion, AttemptId, ConversationId, ExecutionSessionId,
    Task, TaskContract, TaskId, TaskState, TabId, WorkflowId, WorkspaceId,
)
from age_new.domain.events import DomainEvent
from age_new.domain.resource_leases import ResourceAccessMode, ResourceKind
from age_new.model_registry import ToolCallProposal
from age_new.persistence import SQLiteDatabase
from age_new.policy_runtime import PolicyPrincipal, PolicyRules, PolicyRuntime
from age_new.resource_lease_manager import ResourceLeaseManager, ResourceLeaseRequest
from age_new.task_assignment import TaskAssignmentService
from age_new.task_leases import TaskLeaseManager
from age_new.tool_executor import (
    ToolExecutionContext, ToolExecutionError, ToolExecutor, ToolOperationNotReplayable,
)
from age_new.tool_registry import ToolRegistry
from age_new.artifacts import LocalFilesystemArtifactStorage


_GTK_FIXTURE = r'''
import gi
gi.require_version("Gtk", "3.0")
from gi.repository import Gtk
window = Gtk.Window(title="Age New CUA Executor Fixture")
window.set_default_size(360, 160)
box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
label = Gtk.Label(label="Count: 0")
button = Gtk.Button(label="Increment")
state = {"count": 0}
def increment(_button):
    state["count"] += 1
    label.set_text("Count: " + str(state["count"]))
button.connect("clicked", increment)
box.pack_start(label, True, True, 0)
box.pack_start(button, True, True, 0)
window.add(box)
window.connect("destroy", Gtk.main_quit)
window.show_all()
Gtk.main()
'''


@unittest.skipUnless(
    platform.system() == "Linux"
    and bool(os.environ.get("AGE_NEW_CUA_REAL_E2E"))
    and bool(os.environ.get("DISPLAY"))
    and bool(os.environ.get("AGE_NEW_CUA_DRIVER_BINARY"))
    and bool(os.environ.get("AGE_NEW_CUA_DRIVER_BINARY_SHA256")),
    "requires the verified Cua Driver binary and X11/AT-SPI desktop",
)
class CuaToolExecutionE2ETests(unittest.TestCase):
    def test_approved_click_and_unknown_outcome_use_the_full_policy_journal_path(self):
        app = subprocess.Popen(
            ["/usr/bin/python3", "-c", _GTK_FIXTURE],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env={**os.environ, "GTK_A11Y": "1"},
        )
        provider = None
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            database = SQLiteDatabase(root / "cua-e2e.sqlite3")
            database.initialize()
            workspace_id = WorkspaceId("workspace-cua-e2e")
            task_id = TaskId("task-cua-e2e")
            tab_id = TabId("tab-cua-e2e")
            execution_id = ExecutionSessionId("session-cua-e2e")
            now = datetime.now(timezone.utc)
            agent = AgentRuntime(database).ensure_primary_agent(
                workspace_id, tab_id, ConversationId("conversation-cua-e2e"),
            )
            capabilities = ("desktop.inspect", "desktop.click")
            task = Task(
                TaskContract(
                    task_id=task_id,
                    workspace_id=workspace_id,
                    goal="Increment a native GTK counter through the bounded CUA adapter",
                    scope="One host-approved Python fixture process and one exact window",
                    acceptance_criteria=(
                        AcceptanceCriterion(
                            "counter-incremented",
                            "An approved CUA click increments the native GTK counter exactly once",
                            ("operation-succeeded", "post-action-observation"),
                        ),
                        AcceptanceCriterion(
                            "unknown-not-replayed",
                            "A lost post-action observation is journaled as OUTCOME_UNKNOWN and never replayed",
                            ("outcome-unknown", "replay-rejected"),
                        ),
                    ),
                    permissions=capabilities,
                ),
                workflow_id=WorkflowId("workflow-cua-e2e"),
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
                task_id, agent.agent.contract.agent_id,
                AttemptId("attempt-cua-e2e"), execution_id,
                lease_ttl_seconds=180,
            )
            task_lease = assignment.lease.lease
            provider = CuaDriverDesktopProvider(
                allowed_executables=("/usr/bin/python3",),
                binary_path=os.environ["AGE_NEW_CUA_DRIVER_BINARY"],
                expected_binary_sha256=os.environ["AGE_NEW_CUA_DRIVER_BINARY_SHA256"],
                action_timeout_seconds=20,
            )
            try:
                windows = []
                deadline = time.monotonic() + 20
                while time.monotonic() < deadline and app.poll() is None:
                    try:
                        windows = provider.discover_windows(app.pid)
                    except Exception:
                        windows = []
                    if any(item["title"] == "Age New CUA Executor Fixture" for item in windows):
                        break
                    time.sleep(0.25)
                window = next(
                    (item for item in windows if item["title"] == "Age New CUA Executor Fixture"),
                    None,
                )
                self.assertIsNotNone(window, "bounded CUA Driver did not discover the GTK fixture")
                session_id = provider.open_session(
                    execution_id, pid=app.pid, window_id=window["window_id"],
                )

                resource_manager = ResourceLeaseManager(database)
                resource_id = provider.resource_id({"session_id": session_id})
                resource = resource_manager.acquire(
                    task_id,
                    agent.agent.contract.agent_id,
                    task_lease.attempt_id,
                    task_lease.execution_session_id,
                    task_lease.lease_id,
                    task_lease.fencing_token,
                    ResourceLeaseRequest(resource_id, ResourceKind.DESKTOP, ResourceAccessMode.EXCLUSIVE),
                    ttl_seconds=180,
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
                    principal_id="cua-e2e-principal",
                    workspace_id=str(workspace_id),
                    capabilities=frozenset(capabilities),
                    resource_scopes=frozenset({f"workspace:{workspace_id}"}),
                )
                approved_actions = set()

                def verify_approval(reference, request):
                    return (
                        reference == "test-approval:" + request.arguments_sha256
                        and (request.action, request.arguments_sha256) in approved_actions
                        and request.capability == "desktop." + request.action
                        and request.resource_lease_id == str(resource.lease.lease_id)
                        and request.origin is None
                    )

                policy = PolicyRuntime(
                    PolicyRules(
                        policy_version="cua-e2e-policy-v1",
                        allowed_capabilities=frozenset(capabilities),
                        allowed_origins=frozenset(),
                        max_observation_age_seconds=30,
                        max_decision_age_seconds=10,
                    ),
                    approval_verifier=verify_approval,
                )
                base_context = ToolExecutionContext(
                    principal=principal,
                    task_lease_id=task_lease.lease_id,
                    task_fencing_token=task_lease.fencing_token,
                    resource_lease_id=resource.lease.lease_id,
                    resource_fencing_token=resource.lease.fencing_token,
                )
                artifact_storage = LocalFilesystemArtifactStorage(root / "cua-artifacts", max_bytes=1_000_000)
                executor = ToolExecutor(
                    snapshot, policy, TaskLeaseManager(database), resource_manager,
                    database, artifact_storage,
                )

                def proposal(call_id, name, arguments):
                    return ToolCallProposal(
                        call_id, name,
                        json.dumps(arguments, sort_keys=True, separators=(",", ":")),
                    )

                def observed_context(observation=None, *, approval_reference=None):
                    from dataclasses import replace
                    if observation is None:
                        return base_context
                    return replace(
                        base_context,
                        observation_id=observation["observation_id"],
                        observation_version=observation["revision"],
                        observed_at=datetime.fromisoformat(observation["observed_at"]),
                        approval_reference=approval_reference,
                    )

                inspect_args = {"session_id": session_id}
                inspected = executor.execute(
                    proposal("cua-e2e-inspect-1", "desktop_inspect_v1", inspect_args),
                    observed_context(),
                    idempotency_key="cua-e2e-inspect-1",
                )
                self.assertEqual(inspected.status.value, "succeeded")
                observation = inspected.result
                target = next(item for item in observation["elements"] if item["label"] == "Increment")
                click_args = {
                    "session_id": session_id,
                    "expected_revision": observation["revision"],
                    "expected_snapshot_hash": observation["snapshot_hash"],
                    "target_ref": target["target_ref"],
                }
                click_proposal = proposal("cua-e2e-click-1", "desktop_click_v1", click_args)
                click_digest = snapshot.arguments_sha256(click_proposal)
                approved_actions.add(("click", click_digest))
                with self.assertRaises(ToolExecutionError) as denied:
                    executor.execute(
                        click_proposal,
                        observed_context(observation, approval_reference="not-approved"),
                        idempotency_key="cua-e2e-click-denied",
                    )
                self.assertEqual(denied.exception.status.value, "failed")

                clicked = executor.execute(
                    click_proposal,
                    observed_context(
                        observation, approval_reference="test-approval:" + click_digest,
                    ),
                    idempotency_key="cua-e2e-click-1",
                )
                self.assertEqual(clicked.status.value, "succeeded")
                self.assertTrue(clicked.result["verified_change"])
                observation = clicked.result["observation"]
                self.assertTrue(any(item["label"] == "Count: 1" for item in observation["elements"]))

                unknown_args = {
                    "session_id": session_id,
                    "expected_revision": observation["revision"],
                    "expected_snapshot_hash": observation["snapshot_hash"],
                    "target_ref": next(
                        item["target_ref"] for item in observation["elements"]
                        if item["label"] == "Increment"
                    ),
                }
                unknown_proposal = proposal("cua-e2e-click-unknown", "desktop_click_v1", unknown_args)
                unknown_digest = snapshot.arguments_sha256(unknown_proposal)
                approved_actions.add(("click", unknown_digest))
                original_observe = provider._observe

                def lose_post_action_observation(_session, **_kwargs):
                    raise TimeoutError("simulated loss after CUA dispatched the click")

                provider._observe = lose_post_action_observation
                try:
                    with self.assertRaises(ToolExecutionError) as unknown:
                        executor.execute(
                            unknown_proposal,
                            observed_context(
                                observation, approval_reference="test-approval:" + unknown_digest,
                            ),
                            idempotency_key="cua-e2e-click-unknown",
                        )
                finally:
                    provider._observe = original_observe
                self.assertEqual(unknown.exception.status.value, "outcome_unknown")

                after_unknown_args = {
                    "session_id": session_id,
                    "expected_revision": observation["revision"],
                    "expected_snapshot_hash": observation["snapshot_hash"],
                }
                after_unknown = executor.execute(
                    proposal("cua-e2e-inspect-2", "desktop_inspect_v1", after_unknown_args),
                    observed_context(observation),
                    idempotency_key="cua-e2e-inspect-2",
                )
                self.assertEqual(after_unknown.status.value, "succeeded")
                self.assertTrue(any(item["label"] == "Count: 2" for item in after_unknown.result["elements"]))
                with self.assertRaises(ToolOperationNotReplayable):
                    executor.execute(
                        unknown_proposal,
                        observed_context(
                            observation, approval_reference="test-approval:" + unknown_digest,
                        ),
                        idempotency_key="cua-e2e-click-unknown",
                    )

                with database.transaction() as unit:
                    operations = unit.list_task_operations(task_id)
                    final_resource = unit.get_resource_lease(resource.lease.lease_id)
                self.assertEqual(len(operations), 5)
                self.assertEqual(sum(item.status.value == "succeeded" for item in operations), 3)
                self.assertEqual(sum(item.status.value == "failed" for item in operations), 1)
                self.assertEqual(sum(item.status.value == "outcome_unknown" for item in operations), 1)
                self.assertTrue(all(item.policy_decision_ref for item in operations))
                self.assertEqual(final_resource.lease.status.value, "active")
            finally:
                provider.close()
                app.terminate()
                try:
                    app.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    app.kill()
                    app.wait(timeout=5)


if __name__ == "__main__":
    unittest.main()
