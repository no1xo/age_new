"""End-to-end Playwright actions through ToolExecutor, PolicyRuntime and durable journals."""
from contextlib import contextmanager
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer
from importlib.util import find_spec
import json
import tempfile
import time
from threading import Thread
import unittest
from pathlib import Path

from tests.test_playwright_browser_provider import _FixtureHandler

from age_new.agent_runtime import AgentRuntime
from age_new.artifacts import LocalFilesystemArtifactStorage
from age_new.domain import (
    AcceptanceCriterion, AttemptId, ConversationId, ExecutionSessionId,
    Task, TaskContract, TaskId, TaskState, TabId, WorkflowId, WorkspaceId,
)
from age_new.domain.events import DomainEvent
from age_new.domain.graph import ScopeRef, ScopeType
from age_new.domain.ids import ArtifactReferenceId
from age_new.domain.resource_leases import ResourceAccessMode, ResourceKind
from age_new.model_registry import ToolCallProposal
from age_new.persistence import RecoveryDisposition, RecoveryPlanner, SQLiteDatabase
from age_new.persistence.artifact_access import ArtifactReadService
from age_new.persistence.artifact_catalog import ArtifactCatalog
from age_new.policy_runtime import PolicyPrincipal, PolicyRules, PolicyRuntime
from age_new.playwright_browser_provider import PlaywrightBrowserProvider
from age_new.resource_lease_manager import ResourceLeaseManager, ResourceLeaseRequest
from age_new.task_assignment import TaskAssignmentService
from age_new.task_leases import TaskLeaseManager
from age_new.tool_executor import ToolExecutionContext, ToolExecutionError, ToolExecutor, ToolOperationNotReplayable
from age_new.tool_registry import ToolRegistry


@unittest.skipUnless(find_spec("playwright"), "install the optional browser extra")
class PlaywrightToolExecutionE2ETests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _FixtureHandler)
        cls.thread = Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.url = f"http://127.0.0.1:{cls.server.server_address[1]}/"
        cls.origin = f"http://127.0.0.1:{cls.server.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=2)

    def test_browser_actions_execute_through_policy_leases_and_operation_journal(self):
        capabilities = (
            "browser.navigate", "browser.click", "browser.fill", "browser.submit",
            "browser.inspect", "browser.screenshot", "browser.download",
        )
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            database = SQLiteDatabase(root / "browser-e2e.sqlite3")
            database.initialize()
            workspace_id = WorkspaceId("workspace-playwright-e2e")
            task_id = TaskId("task-playwright-e2e")
            tab_id = TabId("tab-playwright-e2e")
            execution_id = ExecutionSessionId("session-playwright-e2e")
            now = datetime.now(timezone.utc)
            agent = AgentRuntime(database).ensure_primary_agent(
                workspace_id, tab_id, ConversationId("conversation-playwright-e2e"),
            )
            task = Task(
                TaskContract(
                    task_id=task_id,
                    workspace_id=workspace_id,
                    goal="Execute a bounded browser form interaction",
                    scope="One loopback-only test page and one isolated browser context",
                    acceptance_criteria=(
                        AcceptanceCriterion(
                            "form-submitted",
                            "The test form is filled and submitted through policy-bound tools",
                            ("operation-succeeded", "post-action-observation"),
                        ),
                    ),
                    permissions=capabilities,
                ),
                workflow_id=WorkflowId("workflow-playwright-e2e"),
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
                AttemptId("attempt-playwright-e2e"), execution_id,
                lease_ttl_seconds=180,
            )
            task_lease = assignment.lease.lease
            provider = PlaywrightBrowserProvider(allowed_origins=(self.origin,), headless=True)
            session_id = provider.open_session(tab_id, execution_id)
            resource_manager = ResourceLeaseManager(database)
            resource_id = provider.resource_id({"session_id": str(session_id)})
            resource = resource_manager.acquire(
                task_id,
                agent.agent.contract.agent_id,
                task_lease.attempt_id,
                task_lease.execution_session_id,
                task_lease.lease_id,
                task_lease.fencing_token,
                ResourceLeaseRequest(resource_id, ResourceKind.BROWSER_TAB, ResourceAccessMode.EXCLUSIVE),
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
                principal_id="playwright-e2e-principal",
                workspace_id=str(workspace_id),
                capabilities=frozenset(capabilities),
                resource_scopes=frozenset({f"workspace:{workspace_id}"}),
            )
            approved_actions = set()

            def verify_approval(reference, request):
                return (
                    reference == "test-approval:" + request.arguments_sha256
                    and (request.action, request.arguments_sha256) in approved_actions
                    and request.capability == "browser." + request.action
                    and request.origin == self.origin
                    and request.tab_id == str(tab_id)
                    and request.resource_lease_id == str(resource.lease.lease_id)
                )

            policy = PolicyRuntime(
                PolicyRules(
                    policy_version="playwright-e2e-policy-v1",
                    allowed_capabilities=frozenset(capabilities),
                    allowed_origins=frozenset({self.origin}),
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
            artifact_storage = LocalFilesystemArtifactStorage(root / "browser-results", max_bytes=6_000_000)
            executor = ToolExecutor(
                snapshot, policy, TaskLeaseManager(database), resource_manager,
                database, artifact_storage,
            )

            def proposal(call_id, name, arguments):
                return ToolCallProposal(
                    call_id, name,
                    json.dumps(arguments, sort_keys=True, separators=(",", ":")),
                )

            def execute(call_id, name, arguments, context, key):
                return executor.execute(
                    proposal(call_id, name, arguments), context,
                    idempotency_key=key,
                )

            def observed_context(observation, *, approval_reference=None):
                from dataclasses import replace
                return replace(
                    base_context,
                    tab_id=observation["tab_id"],
                    origin=observation["origin"],
                    observation_id=observation["observation_id"],
                    observation_version=observation["revision"],
                    observed_at=datetime.fromisoformat(observation["observed_at"]),
                    approval_reference=approval_reference,
                )

            try:
                navigation = execute(
                    "playwright-e2e-navigate", "browser_navigate_v1",
                    {"session_id": str(session_id), "url": self.url},
                    base_context, "playwright-e2e-navigate",
                )
                self.assertEqual(navigation.status.value, "succeeded")
                observation = navigation.result
                screenshot_args = {
                    "session_id": str(session_id),
                    "expected_revision": observation["revision"],
                    "expected_snapshot_hash": observation["snapshot_hash"],
                }
                screenshot_proposal = proposal(
                    "playwright-e2e-screenshot", "browser_screenshot_v1", screenshot_args,
                )
                screenshot_digest = snapshot.arguments_sha256(screenshot_proposal)
                approved_actions.add(("screenshot", screenshot_digest))
                screenshot = executor.execute(
                    screenshot_proposal,
                    observed_context(observation, approval_reference="test-approval:" + screenshot_digest),
                    idempotency_key="playwright-e2e-screenshot",
                )
                self.assertEqual(screenshot.status.value, "succeeded")
                screenshot_metadata = screenshot.result["artifacts"][0]
                self.assertEqual(screenshot_metadata["media_type"], "image/png")
                self.assertNotIn("data", screenshot.result)
                artifact_reader = ArtifactReadService(ArtifactCatalog(), artifact_storage)
                with database.transaction() as unit:
                    with artifact_reader.open_verified(
                        unit.connection,
                        ArtifactReferenceId(screenshot_metadata["reference_id"]),
                        principal_scope=ScopeRef(ScopeType.WORKSPACE, workspace_id),
                        max_bytes=5_242_880,
                    ) as stream:
                        screenshot_bytes = stream.read()
                self.assertTrue(screenshot_bytes.startswith(b"\x89PNG\r\n\x1a\n"))

                download_args = {
                    "session_id": str(session_id),
                    "expected_revision": observation["revision"],
                    "expected_snapshot_hash": observation["snapshot_hash"],
                    "target_ref": "slot-6",
                }
                download_proposal = proposal(
                    "playwright-e2e-download", "browser_download_v1", download_args,
                )
                download_digest = snapshot.arguments_sha256(download_proposal)
                approved_actions.add(("download", download_digest))
                downloaded = executor.execute(
                    download_proposal,
                    observed_context(observation, approval_reference="test-approval:" + download_digest),
                    idempotency_key="playwright-e2e-download",
                )
                self.assertEqual(downloaded.status.value, "succeeded")
                download_metadata = downloaded.result["artifacts"][0]
                self.assertEqual(download_metadata["media_type"], "application/octet-stream")
                self.assertNotIn("data", downloaded.result)
                self.assertEqual(download_metadata["file_name"], "fixture_report.bin")
                with database.transaction() as unit:
                    with artifact_reader.open_verified(
                        unit.connection,
                        ArtifactReferenceId(download_metadata["reference_id"]),
                        principal_scope=ScopeRef(ScopeType.WORKSPACE, workspace_id),
                        max_bytes=5_242_880,
                    ) as stream:
                        self.assertEqual(stream.read(), b"age-new-playwright-download-fixture")

                fill_args = {
                    "session_id": str(session_id),
                    "expected_revision": observation["revision"],
                    "expected_snapshot_hash": observation["snapshot_hash"],
                    "target_ref": "slot-1",
                    "value": "durable policy path",
                }
                filled = execute(
                    "playwright-e2e-fill", "browser_fill_v1", fill_args,
                    observed_context(observation), "playwright-e2e-fill",
                )
                self.assertEqual(filled.status.value, "succeeded")
                observation = filled.result["observation"]

                click_args = {
                    "session_id": str(session_id),
                    "expected_revision": observation["revision"],
                    "expected_snapshot_hash": observation["snapshot_hash"],
                    "target_ref": "slot-4",
                }
                clicked = execute(
                    "playwright-e2e-click", "browser_click_v1", click_args,
                    observed_context(observation), "playwright-e2e-click",
                )
                self.assertEqual(clicked.status.value, "succeeded")
                observation = clicked.result["observation"]

                submit_args = {
                    "session_id": str(session_id),
                    "expected_revision": observation["revision"],
                    "expected_snapshot_hash": observation["snapshot_hash"],
                    "target_ref": "slot-2",
                }
                submit_proposal = proposal("playwright-e2e-submit", "browser_submit_v1", submit_args)
                submit_digest = snapshot.arguments_sha256(submit_proposal)
                approved_actions.add(("submit", submit_digest))
                submitted = executor.execute(
                    submit_proposal,
                    observed_context(observation, approval_reference="test-approval:" + submit_digest),
                    idempotency_key="playwright-e2e-submit",
                )
                self.assertEqual(submitted.status.value, "succeeded")
                self.assertEqual(provider._sessions[str(session_id)].page.locator("#query").input_value(), "durable policy path")
                self.assertEqual(provider._sessions[str(session_id)].page.locator("#status").inner_text(), "submitted")
                self.assertTrue(submitted.result["evidence_ref"].startswith("browser-observation:"))

                unknown_observation = submitted.result["observation"]
                unknown_args = {
                    "session_id": str(session_id),
                    "expected_revision": unknown_observation["revision"],
                    "expected_snapshot_hash": unknown_observation["snapshot_hash"],
                    "target_ref": "slot-5",
                }
                unknown_proposal = proposal(
                    "playwright-e2e-unknown", "browser_click_v1", unknown_args,
                )
                original_observe = provider._observe

                post_disconnect_state = {}

                def lose_post_action_observation(_session):
                    import psutil

                    # The click has already changed the page. Terminate the exact
                    # top-level Playwright Chromium process on every CI platform,
                    # identified by its private remote-debugging pipe and profile.
                    post_disconnect_state["status"] = _session.page.locator("#status").inner_text()
                    browser_processes = []
                    for process in psutil.process_iter(["name", "cmdline"]):
                        try:
                            executable_name = (process.info.get("name") or "").lower()
                            argv = process.info.get("cmdline") or []
                            if "chrome" not in executable_name and "chromium" not in executable_name:
                                continue
                            if any(arg.startswith("--type=") for arg in argv):
                                continue
                            if "--remote-debugging-pipe" not in argv:
                                continue
                            if not any(arg.startswith("--user-data-dir=") for arg in argv):
                                continue
                            browser_processes.append(process)
                        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                            continue
                    if len(browser_processes) != 1:
                        raise AssertionError(
                            "must identify exactly one top-level Playwright Chromium browser process"
                        )
                    browser_process = browser_processes[0]
                    try:
                        descendants = browser_process.children(recursive=True)
                    except psutil.NoSuchProcess:
                        descendants = []
                    targets = [browser_process, *descendants]
                    for process in targets:
                        try:
                            process.kill()
                        except psutil.NoSuchProcess:
                            pass
                    _, alive = psutil.wait_procs(targets, timeout=10)
                    if alive:
                        raise AssertionError("Playwright Chromium process tree did not terminate")
                    browser = provider._browser
                    deadline = time.monotonic() + 10
                    while browser.is_connected() and time.monotonic() < deadline:
                        try:
                            # Pump the synchronous Playwright dispatcher so the
                            # browser-close notification reaches provider callbacks.
                            _session.page.wait_for_timeout(50)
                        except Exception:
                            pass
                        time.sleep(0.05)
                    if browser.is_connected():
                        raise AssertionError("Chromium process termination did not disconnect Playwright")
                    try:
                        original_observe(_session)
                    except Exception as error:
                        post_disconnect_state["transport_error"] = type(error).__name__
                        raise
                    raise AssertionError("post-action observation unexpectedly succeeded after process kill")

                provider._observe = lose_post_action_observation
                try:
                    with self.assertRaises(ToolExecutionError) as unknown_result:
                        executor.execute(
                            unknown_proposal,
                            observed_context(unknown_observation),
                            idempotency_key="playwright-e2e-unknown",
                        )
                finally:
                    provider._observe = original_observe
                self.assertEqual(unknown_result.exception.status.value, "outcome_unknown")
                self.assertEqual(post_disconnect_state["status"], "unknown-clicked")
                disconnected_session = provider._sessions[str(session_id)]
                self.assertIn(disconnected_session.unavailable_reason, {"browser_disconnected", "page_closed"})
                self.assertTrue(disconnected_session.state._closed)
                with self.assertRaises(ToolOperationNotReplayable):
                    executor.execute(
                        unknown_proposal,
                        observed_context(unknown_observation),
                        idempotency_key="playwright-e2e-unknown",
                    )

                with database.transaction() as unit:
                    operations = unit.list_task_operations(task_id)
                    final_resource = unit.get_resource_lease(resource.lease.lease_id)
                self.assertEqual(len(operations), 7)
                self.assertEqual(sum(item.status.value == "succeeded" for item in operations), 6)
                self.assertEqual(sum(item.status.value == "outcome_unknown" for item in operations), 1)
                recovery = RecoveryPlanner().inspect(database, task_id)
                self.assertEqual(recovery.disposition, RecoveryDisposition.RECONCILIATION_REQUIRED)
                self.assertEqual(recovery.unresolved_operation_ids, (operations[-1].operation_id,))
                self.assertTrue(all(item.policy_decision_ref for item in operations))
                self.assertEqual(final_resource.lease.status.value, "active")
                for result in (navigation, screenshot, downloaded, filled, clicked, submitted):
                    with artifact_storage.open_verified(result.artifact) as stream:
                        self.assertEqual(len(stream.read()), result.artifact.byte_size)

                # Simulate a process restart while the Task lease and old
                # durable resource lease remain live. The new provider may be
                # given the same logical session ID, but it must get a new
                # resource identity and a separately acquired lease.
                provider.close()
                restarted_provider = PlaywrightBrowserProvider(
                    allowed_origins=(self.origin,), headless=True,
                )
                try:
                    restarted_session_id = restarted_provider.open_session(
                        tab_id, execution_id, session_id=session_id,
                    )
                    self.assertEqual(restarted_session_id, session_id)
                    restarted_resource_id = restarted_provider.resource_id(
                        {"session_id": str(restarted_session_id)}
                    )
                    self.assertNotEqual(restarted_resource_id, resource_id)
                    restarted_resource = resource_manager.acquire(
                        task_id,
                        agent.agent.contract.agent_id,
                        task_lease.attempt_id,
                        task_lease.execution_session_id,
                        task_lease.lease_id,
                        task_lease.fencing_token,
                        ResourceLeaseRequest(
                            restarted_resource_id,
                            ResourceKind.BROWSER_TAB,
                            ResourceAccessMode.EXCLUSIVE,
                        ),
                        ttl_seconds=180,
                    )
                    self.assertNotEqual(
                        restarted_resource.lease.lease_id, resource.lease.lease_id,
                    )
                    self.assertEqual(
                        restarted_resource.lease.execution_session_id, execution_id,
                    )
                    self.assertGreater(restarted_resource.lease.fencing_token, 0)
                    resource_manager.validate(
                        restarted_resource.lease.lease_id,
                        restarted_resource.lease.fencing_token,
                        task_lease.lease_id,
                        task_lease.fencing_token,
                    )
                    # The prior provider's durable lease remains valid as a
                    # historical resource record, but cannot authorize the new
                    # provider because its derived ResourceId is different.
                    with database.transaction() as unit:
                        old_resource_record = unit.get_resource_lease(resource.lease.lease_id)
                    self.assertEqual(old_resource_record.lease.status.value, "active")

                    restarted_registry = ToolRegistry()
                    restarted_provider.register_tools(restarted_registry)
                    restarted_executor = ToolExecutor(
                        restarted_registry.freeze(), policy, TaskLeaseManager(database),
                        resource_manager, database, artifact_storage,
                    )
                    from dataclasses import replace
                    stale_context = replace(
                        base_context,
                        resource_lease_id=restarted_resource.lease.lease_id,
                        resource_fencing_token=restarted_resource.lease.fencing_token,
                        tab_id=unknown_observation["tab_id"],
                        origin=unknown_observation["origin"],
                        observation_id=unknown_observation["observation_id"],
                        observation_version=unknown_observation["revision"],
                        observed_at=datetime.fromisoformat(unknown_observation["observed_at"]),
                    )
                    stale_fill = proposal(
                        "playwright-restart-stale-fill",
                        "browser_fill_v1",
                        {
                            "session_id": str(restarted_session_id),
                            "expected_revision": unknown_observation["revision"],
                            "expected_snapshot_hash": unknown_observation["snapshot_hash"],
                            "target_ref": "slot-1",
                            "value": "must-not-cross-side-effect-boundary",
                        },
                    )
                    guard_entries = []
                    provider_invocations = []
                    original_execute = restarted_provider.execute

                    def track_provider_execute(invocation, *, before_side_effect, side_effect_guard):
                        provider_invocations.append(invocation)
                        @contextmanager
                        def tracked_guard():
                            guard_entries.append("entered")
                            with side_effect_guard():
                                yield
                        return original_execute(
                            invocation,
                            before_side_effect=before_side_effect,
                            side_effect_guard=tracked_guard,
                        )

                    restarted_provider.execute = track_provider_execute
                    old_lease_context = replace(
                        base_context,
                        resource_lease_id=resource.lease.lease_id,
                        resource_fencing_token=resource.lease.fencing_token,
                    )
                    with self.assertRaises(PermissionError):
                        restarted_executor.execute(
                            stale_fill, old_lease_context,
                            idempotency_key="playwright-restart-old-resource-lease",
                        )
                    self.assertEqual(provider_invocations, [])
                    with self.assertRaises(ToolExecutionError) as stale_failure:
                        restarted_executor.execute(
                            stale_fill, stale_context,
                            idempotency_key="playwright-restart-stale-fill",
                        )
                    self.assertEqual(stale_failure.exception.status.value, "outcome_unknown")
                    self.assertEqual(len(provider_invocations), 1)
                    self.assertEqual(guard_entries, [])
                    self.assertIsNone(
                        restarted_provider._sessions[str(restarted_session_id)].state.current_observation
                    )
                    with database.transaction() as unit:
                        restarted_operation = next(
                            item for item in unit.list_task_operations(task_id)
                            if item.idempotency_key == "playwright-restart-stale-fill"
                        )
                        current_new_resource = unit.get_resource_lease(
                            restarted_resource.lease.lease_id
                        )
                    self.assertEqual(restarted_operation.status.value, "outcome_unknown")
                    self.assertEqual(current_new_resource.lease.status.value, "active")
                finally:
                    restarted_provider.close()
            finally:
                provider.close()


if __name__ == "__main__":
    unittest.main()
