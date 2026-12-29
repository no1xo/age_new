"""Model-proposed Playwright navigation through the canonical durable execution path."""
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer
from importlib.util import find_spec
import json
import tempfile
from threading import Thread
import unittest
from unittest.mock import Mock
from pathlib import Path

from tests.test_playwright_browser_provider import _FixtureHandler

from age_new.agent_runtime import AgentRuntime
from age_new.core_runtime import CoreRuntime, CoreRuntimeConfig
from age_new.artifacts import LocalFilesystemArtifactStorage
from age_new.context_compiler import (
    ContextBudget, ContextCompilationRequest, ContextCompiler, ContextLayer,
    ContextSegment, TokenCount,
)
from age_new.domain import (
    AcceptanceCriterion, AgentState, AttemptId, ConversationId,
    CriterionVerification, ExecutionSessionId, Task, TaskContract, TaskId,
    TaskState, TabId, VerificationStatus, WorkflowId, WorkspaceId,
)
from age_new.domain.contexts import ContextAssembly
from age_new.domain.events import DomainEvent
from age_new.domain.graph import ScopeRef, ScopeType
from age_new.domain.ids import ContextAssemblyId, ContextQueryId, ModelId
from age_new.domain.resource_leases import ResourceAccessMode, ResourceKind
from age_new.model_registry import (
    InferenceDispatcher, InferenceRequest, InferenceResponse, ModelCapability,
    ModelDescriptor, ModelModality, ModelRegistry, ProviderRegistry,
    ToolCallProposal,
)
from age_new.native_tool_calls import NativeToolCallCoordinator
from age_new.persistence import OutboxDispatcher, RecoveryDisposition, RecoveryPlanner, SQLiteDatabase
from age_new.persistence.tombstone_journal import TombstoneJournal
from age_new.policy_runtime import PolicyDenied, PolicyPrincipal, PolicyRules, PolicyRuntime
from age_new.playwright_browser_provider import PlaywrightBrowserProvider
from age_new.resource_lease_manager import ResourceLeaseManager, ResourceLeaseRequest
from age_new.task_assignment import TaskAssignmentService
from age_new.task_leases import TaskLeaseManager
from age_new.task_supervisor import TaskSupervisor, TaskSupervisorTransport
from age_new.task_execution import TaskExecutionService
from age_new.task_cancellation import TaskCancellationRegistry
from age_new.token_usage import TokenUsageRecord, TokenUsageSource
from age_new.tool_executor import ToolExecutionContext, ToolExecutionError, ToolExecutor
from age_new.tool_registry import ToolRegistry


class _WordCounter:
    def count_tokens(self, text):
        return TokenCount(len(text.split()), "playwright-native-fixture-tokenizer", True)


@unittest.skipUnless(find_spec("playwright"), "install the optional browser extra")
class NativeToolCallPlaywrightE2ETests(unittest.TestCase):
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

    def test_model_proposal_reaches_playwright_only_through_policy_and_journal(self):
        capabilities = ("browser.navigate",)
        now = datetime.now(timezone.utc)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            database_directory = root / "database"
            journal_directory = root / "journal"
            database_directory.mkdir()
            journal_directory.mkdir()
            journal = TombstoneJournal(journal_directory / "tombstones.jsonl")
            journal.initialize()
            database = SQLiteDatabase(
                database_directory / "native-playwright.sqlite3",
                tombstone_journal=journal,
            )
            database.initialize()
            workspace_id = WorkspaceId("workspace-native-playwright")
            task_id = TaskId("task-native-playwright")
            tab_id = TabId("tab-native-playwright")
            execution_id = ExecutionSessionId("session-native-playwright")
            agent = AgentRuntime(database).ensure_primary_agent(
                workspace_id, tab_id, ConversationId("conversation-native-playwright"),
            )
            task = Task(
                TaskContract(
                    task_id=task_id, workspace_id=workspace_id,
                    goal="Navigate one isolated browser session to the approved loopback fixture",
                    scope="One loopback origin and one isolated Playwright browser context",
                    acceptance_criteria=(AcceptanceCriterion(
                        "fixture-loaded", "The fixture page is loaded",
                        ("operation-succeeded", "post-action-observation"),
                    ),),
                    permissions=capabilities,
                ),
                workflow_id=WorkflowId("workflow-native-playwright"),
                created_at=now, updated_at=now,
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
                AttemptId("attempt-native-playwright"), execution_id,
                lease_ttl_seconds=180,
            )
            task_lease = assignment.lease.lease
            browser = PlaywrightBrowserProvider(allowed_origins=(self.origin,), headless=True)
            session_id = browser.open_session(tab_id, execution_id)
            resource_manager = ResourceLeaseManager(database)
            resource = resource_manager.acquire(
                task_id, agent.agent.contract.agent_id,
                task_lease.attempt_id, task_lease.execution_session_id,
                task_lease.lease_id, task_lease.fencing_token,
                ResourceLeaseRequest(
                    browser.resource_id({"session_id": str(session_id)}),
                    ResourceKind.BROWSER_TAB, ResourceAccessMode.EXCLUSIVE,
                ),
                ttl_seconds=180,
            )
            runtime = None
            try:
                registry = ToolRegistry()
                browser.register_tools(registry)
                snapshot = registry.freeze()
                policy = PolicyRuntime(PolicyRules(
                    policy_version="native-playwright-policy-v1",
                    allowed_capabilities=frozenset(capabilities),
                    allowed_origins=frozenset({self.origin}),
                    max_observation_age_seconds=30,
                    max_decision_age_seconds=10,
                ))
                principal = PolicyPrincipal(
                    principal_id="native-playwright-principal",
                    workspace_id=str(workspace_id),
                    capabilities=frozenset(capabilities),
                    resource_scopes=frozenset({f"workspace:{workspace_id}"}),
                )
                execution_context = ToolExecutionContext(
                    principal=principal,
                    task_lease_id=task_lease.lease_id,
                    task_fencing_token=task_lease.fencing_token,
                    resource_lease_id=resource.lease.lease_id,
                    resource_fencing_token=resource.lease.fencing_token,
                )
                executor_holder = {}
                runtime_services_seen = []

                def build_tool_executor(runtime_database, runtime_task_lease_manager):
                    executor = ToolExecutor(
                        snapshot, policy, runtime_task_lease_manager, resource_manager,
                        runtime_database,
                        LocalFilesystemArtifactStorage(
                            root / "artifacts", max_bytes=2_000_000,
                        ),
                    )
                    executor_holder["executor"] = executor
                    return executor

                def build_ingress_server(_database, **kwargs):
                    runtime_services_seen.append(kwargs["runtime_services"])
                    return Mock()

                runtime = CoreRuntime(
                    CoreRuntimeConfig(
                        database_path=database.path,
                        tombstone_journal_path=journal.path,
                        extension_id="a" * 32,
                        pairing_token="b" * 48,
                        workspace_id=str(workspace_id),
                        browser_bridge_port=0,
                    ),
                    database_factory=lambda _path, tombstone_journal: database,
                    journal_factory=lambda _path: journal,
                    recovery=lambda _database: None,
                    server_factory=build_ingress_server,
                    tool_executor_factory=build_tool_executor,
                )
                runtime.start()
                services = runtime.services
                task_execution = services.task_execution
                self.assertIsNotNone(task_execution)
                self.assertIs(task_execution.database, database)
                self.assertIs(task_execution.task_lease_manager, services.task_lease_manager)
                self.assertIs(task_execution.tool_executor, executor_holder["executor"])
                self.assertIs(executor_holder["executor"].database, database)
                self.assertIs(
                    executor_holder["executor"].task_lease_manager,
                    services.task_lease_manager,
                )
                self.assertIs(runtime_services_seen[0], services)
                task_execution.start(
                    task_id, task_lease.lease_id, task_lease.fencing_token,
                )
                with database.transaction() as unit:
                    self.assertEqual(unit.get_task(task_id).task.state, TaskState.RUNNING)
                executor = executor_holder["executor"]

                model_id = ModelId("native-playwright-model")
                descriptor = ModelDescriptor(
                    model_id=model_id,
                    provider_ref="deterministic-local-fixture",
                    provider_model_ref="fixture-model",
                    context_window_tokens=2048,
                    max_output_tokens=128,
                    tokenizer_id="playwright-native-fixture-tokenizer",
                    capabilities=(ModelCapability.TEXT_GENERATION, ModelCapability.TOOL_CALLING),
                    input_modalities=(ModelModality.TEXT,),
                    output_modalities=(ModelModality.TEXT,),
                )
                class _LocalModelFixture:
                    provider_ref = "deterministic-local-fixture"

                    def __init__(self):
                        self.calls = []

                    def generate(self, selected_model, request):
                        self.calls.append(request.request_ref)
                        tool_calls = ()
                        text = "The fixture page is loaded."
                        finish_reason = "stop"
                        if not request.tool_history:
                            tool_calls = (ToolCallProposal(
                                "model-proposed-navigation",
                                "browser_navigate_v1",
                                json.dumps(
                                    {"session_id": str(session_id), "url": self_url},
                                    sort_keys=True, separators=(",", ":"),
                                ),
                            ),)
                            text = "Navigate to the approved fixture."
                            finish_reason = "tool_calls"
                        usage = TokenUsageRecord(
                            provider_ref=self.provider_ref,
                            model_ref=selected_model.provider_model_ref,
                            request_ref=request.request_ref,
                            input_tokens=request.context.input_tokens,
                            output_tokens=8,
                            total_tokens=request.context.input_tokens + 8,
                            source=TokenUsageSource.PROVIDER_REPORTED,
                            observed_at=datetime.now(timezone.utc),
                        )
                        return InferenceResponse(
                            request_ref=request.request_ref,
                            model_id=selected_model.model_id,
                            provider_request_ref=f"local-fixture-{len(self.calls)}",
                            output_text=text,
                            finish_reason=finish_reason,
                            usage=usage,
                            received_at=datetime.now(timezone.utc),
                            tool_calls=tool_calls,
                        )

                self_url = self.url
                local_model = _LocalModelFixture()
                models = ModelRegistry()
                models.register(descriptor)
                providers = ProviderRegistry()
                providers.register(local_model)
                dispatcher = InferenceDispatcher(models, providers)

                scope = ScopeRef(ScopeType.WORKSPACE, workspace_id)
                assembly = ContextAssembly(
                    assembly_id=ContextAssemblyId("native-playwright-assembly"),
                    query_id=ContextQueryId("native-playwright-query"),
                    scopes=(scope,), facts=(),
                    snapshot_version="native-playwright-snapshot",
                    assembled_at=now, complete=True,
                )
                compilation_request = ContextCompilationRequest(
                    assembly,
                    ContextBudget(2048, 128, 16),
                    (ContextSegment(
                        "task-goal", ContextLayer.TASK,
                        "Navigate to the explicitly approved loopback browser fixture.",
                        required=True,
                    ),),
                )
                counter = _WordCounter()
                compiled = ContextCompiler().compile(compilation_request, counter)
                request = InferenceRequest(
                    request_ref="native-playwright-request-1",
                    model_id=model_id,
                    context=compiled,
                    max_output_tokens=128,
                    required_capabilities=(
                        ModelCapability.TEXT_GENERATION, ModelCapability.TOOL_CALLING,
                    ),
                    tools=snapshot.definitions,
                )
                coordinator = NativeToolCallCoordinator(
                    executor, ContextCompiler(), max_calls_per_response=1,
                    max_rounds=2, max_total_calls=2,
                )
                run = task_execution.run_model_turn(
                    task_id, task_lease.lease_id, task_lease.fencing_token,
                    coordinator, dispatcher, request, compilation_request, counter,
                    lambda _proposal: execution_context,
                    request_ref_factory=lambda _previous, index: f"native-playwright-followup-{index}",
                )

                self.assertEqual(len(local_model.calls), 2)
                self.assertEqual(len(run.tool_rounds), 1)
                completed_round = run.tool_rounds[0]
                self.assertEqual(completed_round.tool_calls[0].name, "browser_navigate_v1")
                self.assertEqual(completed_round.tool_results[0].status.value, "succeeded")
                self.assertEqual(run.final_response.output_text, "The fixture page is loaded.")
                self.assertEqual(len(run.final_request.tool_history), 1)
                self.assertEqual(browser._sessions[str(session_id)].page.url, self.url)

                with database.transaction() as unit:
                    operations = unit.list_task_operations(task_id)
                    lease = unit.get_resource_lease(resource.lease.lease_id)
                self.assertEqual(len(operations), 1)
                self.assertEqual(operations[0].status.value, "succeeded")
                self.assertTrue(operations[0].policy_decision_ref)
                self.assertEqual(lease.lease.status.value, "active")

                # Close the same durable Task only after the browser operation has
                # succeeded and its post-action page state has been independently
                # observed. The terminal transition remains fenced by the Task lease.
                verification = CriterionVerification(
                    "fixture-loaded",
                    VerificationStatus.PASSED,
                    (
                        f"operation:{operations[0].operation_id}",
                        f"browser-url:{browser._sessions[str(session_id)].page.url}",
                    ),
                    "independent-playwright-verifier",
                    datetime.now(timezone.utc),
                )
                task_execution.complete(
                    task_id, task_lease.lease_id, task_lease.fencing_token,
                    (verification,),
                )
                with database.transaction() as unit:
                    succeeded_event = next(
                        event for event in unit.events.list_for_task(unit.connection, task_id)
                        if event.event_type == "task.state_changed"
                        and event.payload.get("state") == TaskState.SUCCEEDED.value
                    )

                # The terminal Task transition has already revoked the Task lease
                # and its resource leases. An explicit release remains idempotent.
                released = TaskLeaseManager(database).release(
                    task_lease.lease_id, task_lease.fencing_token,
                )
                self.assertEqual(released.lease.status.value, "revoked")

                # Supervisor consumes the durable terminal event and reconciles
                # the ACTIVE Agent to DORMANT; duplicate delivery is idempotent.
                supervisor = TaskSupervisor(database)
                terminal = supervisor.handle_event(succeeded_event.event_id)
                transport = TaskSupervisorTransport(supervisor)
                dispatcher = OutboxDispatcher(
                    database, transport, worker_id="native-playwright-e2e",
                )
                delivery = dispatcher.dispatch_once()
                self.assertGreaterEqual(delivery.delivered, 1)
                duplicate = supervisor.handle_event(succeeded_event.event_id)
                self.assertEqual(terminal.decision.action.value, "terminal")
                self.assertFalse(terminal.duplicate)
                self.assertTrue(duplicate.duplicate)

                with database.transaction() as unit:
                    final_task = unit.get_task(task_id)
                    final_agent = unit.get_agent(agent.agent.contract.agent_id)
                    final_task_lease = unit.get_task_lease(task_lease.lease_id)
                    final_resource = unit.get_resource_lease(resource.lease.lease_id)
                self.assertEqual(final_task.task.state, TaskState.SUCCEEDED)
                self.assertEqual(
                    final_task.task.verification_status, VerificationStatus.PASSED,
                )
                self.assertTrue(final_task.task.side_effects_reconciled)
                self.assertEqual(final_agent.agent.state, AgentState.DORMANT)
                self.assertEqual(final_task_lease.lease.status.value, "revoked")
                self.assertEqual(final_resource.lease.status.value, "revoked")
            finally:
                if runtime is not None:
                    runtime.close()
                browser.close()


    def test_model_proposed_playwright_policy_failure_closes_durable_task(self):
        """A denied model-proposed browser action fails the Task without dispatching it."""
        capabilities = ("browser.navigate",)
        now = datetime.now(timezone.utc)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            database = SQLiteDatabase(root / "native-playwright-failure.sqlite3")
            database.initialize()
            workspace_id = WorkspaceId("workspace-native-playwright-failure")
            task_id = TaskId("task-native-playwright-failure")
            tab_id = TabId("tab-native-playwright-failure")
            execution_id = ExecutionSessionId("session-native-playwright-failure")
            agent = AgentRuntime(database).ensure_primary_agent(
                workspace_id, tab_id,
                ConversationId("conversation-native-playwright-failure"),
            )
            task = Task(
                TaskContract(
                    task_id=task_id, workspace_id=workspace_id,
                    goal="Reject a model-proposed navigation outside the approved origin",
                    scope="One isolated Playwright session and one explicitly denied origin",
                    acceptance_criteria=(AcceptanceCriterion(
                        "approved-navigation", "Only the approved origin may be opened",
                        ("policy-allow-decision",),
                    ),),
                    permissions=capabilities,
                ),
                workflow_id=WorkflowId("workflow-native-playwright-failure"),
                created_at=now, updated_at=now,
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
                AttemptId("attempt-native-playwright-failure"), execution_id,
                lease_ttl_seconds=180,
            )
            task_lease = assignment.lease.lease
            browser = PlaywrightBrowserProvider(
                allowed_origins=(self.origin,), headless=True,
            )
            session_id = browser.open_session(tab_id, execution_id)
            resource_manager = ResourceLeaseManager(database)
            resource = resource_manager.acquire(
                task_id, agent.agent.contract.agent_id,
                task_lease.attempt_id, task_lease.execution_session_id,
                task_lease.lease_id, task_lease.fencing_token,
                ResourceLeaseRequest(
                    browser.resource_id({"session_id": str(session_id)}),
                    ResourceKind.BROWSER_TAB, ResourceAccessMode.EXCLUSIVE,
                ),
                ttl_seconds=180,
            )
            try:
                with database.transaction() as unit:
                    current = unit.get_task(task_id)
                    running = current.task.transition(
                        TaskState.RUNNING, at=datetime.now(timezone.utc),
                    )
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
                browser.register_tools(registry)
                snapshot = registry.freeze()
                policy = PolicyRuntime(PolicyRules(
                    policy_version="native-playwright-failure-policy-v1",
                    allowed_capabilities=frozenset(capabilities),
                    allowed_origins=frozenset({self.origin}),
                    max_observation_age_seconds=30,
                    max_decision_age_seconds=10,
                ))
                principal = PolicyPrincipal(
                    principal_id="native-playwright-failure-principal",
                    workspace_id=str(workspace_id),
                    capabilities=frozenset(capabilities),
                    resource_scopes=frozenset({f"workspace:{workspace_id}"}),
                )
                execution_context = ToolExecutionContext(
                    principal=principal,
                    task_lease_id=task_lease.lease_id,
                    task_fencing_token=task_lease.fencing_token,
                    resource_lease_id=resource.lease.lease_id,
                    resource_fencing_token=resource.lease.fencing_token,
                    tab_id=str(tab_id),
                    origin="https://denied.invalid",
                )
                executor = ToolExecutor(
                    snapshot, policy, TaskLeaseManager(database), resource_manager,
                    database,
                    LocalFilesystemArtifactStorage(
                        root / "artifacts", max_bytes=2_000_000,
                    ),
                )

                model_id = ModelId("native-playwright-failure-model")
                descriptor = ModelDescriptor(
                    model_id=model_id,
                    provider_ref="deterministic-failure-fixture",
                    provider_model_ref="fixture-model",
                    context_window_tokens=2048,
                    max_output_tokens=128,
                    tokenizer_id="playwright-native-fixture-tokenizer",
                    capabilities=(
                        ModelCapability.TEXT_GENERATION, ModelCapability.TOOL_CALLING,
                    ),
                    input_modalities=(ModelModality.TEXT,),
                    output_modalities=(ModelModality.TEXT,),
                )

                class _DeniedNavigationModel:
                    provider_ref = "deterministic-failure-fixture"

                    def __init__(self):
                        self.calls = []

                    def generate(self, selected_model, request):
                        self.calls.append(request.request_ref)
                        tool_calls = ()
                        text = "The navigation was rejected by policy."
                        finish_reason = "stop"
                        if not request.tool_history:
                            tool_calls = (ToolCallProposal(
                                "model-proposed-denied-navigation",
                                "browser_navigate_v1",
                                json.dumps({
                                    "session_id": str(session_id),
                                    "url": "https://denied.invalid/",
                                }, sort_keys=True, separators=(",", ":")),
                            ),)
                            text = "Attempt the proposed navigation."
                            finish_reason = "tool_calls"
                        usage = TokenUsageRecord(
                            provider_ref=self.provider_ref,
                            model_ref=selected_model.provider_model_ref,
                            request_ref=request.request_ref,
                            input_tokens=request.context.input_tokens,
                            output_tokens=8,
                            total_tokens=request.context.input_tokens + 8,
                            source=TokenUsageSource.PROVIDER_REPORTED,
                            observed_at=datetime.now(timezone.utc),
                        )
                        return InferenceResponse(
                            request_ref=request.request_ref,
                            model_id=selected_model.model_id,
                            provider_request_ref=f"failure-fixture-{request.request_ref}",
                            output_text=text,
                            finish_reason=finish_reason,
                            usage=usage,
                            received_at=datetime.now(timezone.utc),
                            tool_calls=tool_calls,
                        )

                models = ModelRegistry()
                models.register(descriptor)
                providers = ProviderRegistry()
                model_provider = _DeniedNavigationModel()
                providers.register(model_provider)
                dispatcher = InferenceDispatcher(models, providers)
                scope = ScopeRef(ScopeType.WORKSPACE, workspace_id)
                assembly = ContextAssembly(
                    assembly_id=ContextAssemblyId("native-playwright-failure-assembly"),
                    query_id=ContextQueryId("native-playwright-failure-query"),
                    scopes=(scope,), facts=(),
                    snapshot_version="native-playwright-failure-snapshot",
                    assembled_at=now, complete=True,
                )
                compilation_request = ContextCompilationRequest(
                    assembly,
                    ContextBudget(2048, 128, 16),
                    (ContextSegment(
                        "task-goal", ContextLayer.TASK,
                        "Do not navigate outside the approved loopback origin.",
                        required=True,
                    ),),
                )
                counter = _WordCounter()
                compiled = ContextCompiler().compile(compilation_request, counter)
                request = InferenceRequest(
                    request_ref="native-playwright-failure-request",
                    model_id=model_id,
                    context=compiled,
                    max_output_tokens=128,
                    required_capabilities=(
                        ModelCapability.TEXT_GENERATION, ModelCapability.TOOL_CALLING,
                    ),
                    tools=snapshot.definitions,
                )
                coordinator = NativeToolCallCoordinator(
                    executor, ContextCompiler(), max_calls_per_response=1,
                    max_rounds=2, max_total_calls=2,
                )
                with self.assertRaises(PolicyDenied):
                    coordinator.run(
                        dispatcher, request, compilation_request, counter,
                        lambda _proposal: execution_context,
                        request_ref_factory=lambda _previous, index: (
                            f"native-playwright-failure-followup-{index}"
                        ),
                    )

                # Authorization fails before an operation intent is persisted or
                # the browser provider is invoked; no retry/follow-up is issued.
                self.assertEqual(len(model_provider.calls), 1)
                self.assertEqual(
                    browser._sessions[str(session_id)].page.url, "about:blank",
                )
                with database.transaction() as unit:
                    operations = unit.list_task_operations(task_id)
                self.assertEqual(operations, ())

                failed_at = datetime.now(timezone.utc)
                with database.transaction() as unit:
                    current = unit.get_task(task_id)
                    failed = current.task.transition(TaskState.FAILED, at=failed_at)
                    failed_event = DomainEvent.now(
                        event_type="task.state_changed",
                        sequence=unit.next_task_event_sequence(task_id),
                        payload={"state": failed.state.value},
                        workspace_id=workspace_id, task_id=task_id,
                        agent_id=agent.agent.contract.agent_id,
                        execution_session_id=execution_id,
                    )
                    unit.update_task(
                        failed, failed_event,
                        expected_version=current.version,
                        lease_id=task_lease.lease_id,
                        fencing_token=task_lease.fencing_token,
                        lease_now=failed_at,
                    )

                supervisor = TaskSupervisor(database)
                terminal = supervisor.handle_event(failed_event.event_id)
                duplicate = supervisor.handle_event(failed_event.event_id)
                self.assertEqual(terminal.decision.action.value, "terminal")
                self.assertFalse(terminal.duplicate)
                self.assertTrue(duplicate.duplicate)
                with database.transaction() as unit:
                    final_task = unit.get_task(task_id)
                    final_agent = unit.get_agent(agent.agent.contract.agent_id)
                    final_task_lease = unit.get_task_lease(task_lease.lease_id)
                    final_resource = unit.get_resource_lease(resource.lease.lease_id)
                self.assertEqual(final_task.task.state, TaskState.FAILED)
                self.assertEqual(final_agent.agent.state, AgentState.DORMANT)
                self.assertEqual(final_task_lease.lease.status.value, "revoked")
                self.assertEqual(final_resource.lease.status.value, "revoked")
            finally:
                browser.close()


    def test_model_proposed_playwright_cancellation_lifecycle(self):
        capabilities = ("browser.navigate",)
        now = datetime.now(timezone.utc)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            database = SQLiteDatabase(root / "native-playwright-cancellation.sqlite3")
            database.initialize()
            workspace_id = WorkspaceId("workspace-native-playwright-cancellation")
            task_id = TaskId("task-native-playwright-cancellation")
            tab_id = TabId("tab-native-playwright-cancellation")
            execution_id = ExecutionSessionId("session-native-playwright-cancellation")
            agent = AgentRuntime(database).ensure_primary_agent(
                workspace_id, tab_id, ConversationId("conversation-native-playwright-cancellation"),
            )
            task = Task(
                TaskContract(
                    task_id=task_id, workspace_id=workspace_id,
                    goal="Exercise cancellation after a real Playwright side effect",
                    scope="One loopback origin and one isolated Playwright browser context",
                    acceptance_criteria=(AcceptanceCriterion(
                        "fixture-loaded", "The fixture navigation completed",
                        ("operation-succeeded", "post-action-observation"),
                    ),),
                    permissions=capabilities,
                ),
                workflow_id=WorkflowId("workflow-native-playwright-cancellation"),
                created_at=now, updated_at=now,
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
                AttemptId("attempt-native-playwright-cancellation"), execution_id,
                lease_ttl_seconds=180,
            )
            task_lease = assignment.lease.lease
            browser = PlaywrightBrowserProvider(allowed_origins=(self.origin,), headless=True)
            session_id = browser.open_session(tab_id, execution_id)
            resource_manager = ResourceLeaseManager(database)
            resource = resource_manager.acquire(
                task_id, agent.agent.contract.agent_id,
                task_lease.attempt_id, task_lease.execution_session_id,
                task_lease.lease_id, task_lease.fencing_token,
                ResourceLeaseRequest(
                    browser.resource_id({"session_id": str(session_id)}),
                    ResourceKind.BROWSER_TAB, ResourceAccessMode.EXCLUSIVE,
                ),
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

            cancellation_registry = TaskCancellationRegistry()
            cancellation_token = cancellation_registry.register(task_id)
            clock_value = [datetime.now(timezone.utc)]
            try:
                registry = ToolRegistry()
                browser.register_tools(registry)
                snapshot = registry.freeze()
                policy = PolicyRuntime(PolicyRules(
                    policy_version="native-playwright-cancellation-policy-v1",
                    allowed_capabilities=frozenset(capabilities),
                    allowed_origins=frozenset({self.origin}),
                    max_observation_age_seconds=30,
                    max_decision_age_seconds=10,
                ))
                principal = PolicyPrincipal(
                    principal_id="native-playwright-cancellation-principal",
                    workspace_id=str(workspace_id),
                    capabilities=frozenset(capabilities),
                    resource_scopes=frozenset({f"workspace:{workspace_id}"}),
                )
                execution_context = ToolExecutionContext(
                    principal=principal,
                    task_lease_id=task_lease.lease_id,
                    task_fencing_token=task_lease.fencing_token,
                    resource_lease_id=resource.lease.lease_id,
                    resource_fencing_token=resource.lease.fencing_token,
                    cancellation_check=lambda: cancellation_token.is_cancelled,
                )
                executor = ToolExecutor(
                    snapshot, policy, TaskLeaseManager(database), resource_manager,
                    database,
                    LocalFilesystemArtifactStorage(root / "artifacts", max_bytes=2_000_000),
                    clock=lambda: clock_value[0],
                )

                model_id = ModelId("native-playwright-cancellation-model")
                descriptor = ModelDescriptor(
                    model_id=model_id,
                    provider_ref="deterministic-local-fixture",
                    provider_model_ref="fixture-model",
                    context_window_tokens=2048,
                    max_output_tokens=128,
                    tokenizer_id="playwright-native-fixture-tokenizer",
                    capabilities=(ModelCapability.TEXT_GENERATION, ModelCapability.TOOL_CALLING),
                    input_modalities=(ModelModality.TEXT,),
                    output_modalities=(ModelModality.TEXT,),
                )
                class _LocalModelFixture:
                    provider_ref = "deterministic-local-fixture"

                    def __init__(self):
                        self.calls = []

                    def generate(self, selected_model, request):
                        self.calls.append(request.request_ref)
                        tool_calls = ()
                        text = "The fixture page is loaded."
                        finish_reason = "stop"
                        if not request.tool_history:
                            tool_calls = (ToolCallProposal(
                                "model-proposed-navigation",
                                "browser_navigate_v1",
                                json.dumps(
                                    {"session_id": str(session_id), "url": self_url},
                                    sort_keys=True, separators=(",", ":"),
                                ),
                            ),)
                            text = "Navigate to the approved fixture."
                            finish_reason = "tool_calls"
                        usage = TokenUsageRecord(
                            provider_ref=self.provider_ref,
                            model_ref=selected_model.provider_model_ref,
                            request_ref=request.request_ref,
                            input_tokens=request.context.input_tokens,
                            output_tokens=8,
                            total_tokens=request.context.input_tokens + 8,
                            source=TokenUsageSource.PROVIDER_REPORTED,
                            observed_at=datetime.now(timezone.utc),
                        )
                        return InferenceResponse(
                            request_ref=request.request_ref,
                            model_id=selected_model.model_id,
                            provider_request_ref=f"local-fixture-{len(self.calls)}",
                            output_text=text,
                            finish_reason=finish_reason,
                            usage=usage,
                            received_at=datetime.now(timezone.utc),
                            tool_calls=tool_calls,
                        )

                self_url = self.url
                local_model = _LocalModelFixture()
                models = ModelRegistry()
                models.register(descriptor)
                providers = ProviderRegistry()
                providers.register(local_model)
                dispatcher = InferenceDispatcher(models, providers)

                scope = ScopeRef(ScopeType.WORKSPACE, workspace_id)
                assembly = ContextAssembly(
                    assembly_id=ContextAssemblyId("native-playwright-cancellation-assembly"),
                    query_id=ContextQueryId("native-playwright-cancellation-query"),
                    scopes=(scope,), facts=(),
                    snapshot_version="native-playwright-cancellation-snapshot",
                    assembled_at=now, complete=True,
                )
                compilation_request = ContextCompilationRequest(
                    assembly,
                    ContextBudget(2048, 128, 16),
                    (ContextSegment(
                        "task-goal", ContextLayer.TASK,
                        "Navigate to the explicitly approved loopback browser fixture.",
                        required=True,
                    ),),
                )
                counter = _WordCounter()
                compiled = ContextCompiler().compile(compilation_request, counter)
                request = InferenceRequest(
                    request_ref="native-playwright-cancellation-request-1",
                    model_id=model_id,
                    context=compiled,
                    max_output_tokens=128,
                    required_capabilities=(
                        ModelCapability.TEXT_GENERATION, ModelCapability.TOOL_CALLING,
                    ),
                    tools=snapshot.definitions,
                )
                coordinator = NativeToolCallCoordinator(
                    executor, ContextCompiler(), max_calls_per_response=1,
                    max_rounds=2, max_total_calls=2,
                )
                original_execute = browser.execute

                def execute_then_cancel(invocation, *, before_side_effect, side_effect_guard):
                    result = original_execute(
                        invocation, before_side_effect=before_side_effect,
                        side_effect_guard=side_effect_guard,
                    )
                    cancelled_at = datetime.now(timezone.utc)
                    with database.transaction() as unit:
                        current = unit.get_task(task_id)
                        cancelled = current.task.transition(TaskState.CANCELLED, at=cancelled_at)
                        terminal_event = DomainEvent.now(
                            event_type="task.state_changed",
                            sequence=unit.next_task_event_sequence(task_id),
                            payload={"state": cancelled.state.value},
                            workspace_id=workspace_id, task_id=task_id,
                            agent_id=agent.agent.contract.agent_id,
                            execution_session_id=execution_id,
                        )
                        unit.update_task(
                            cancelled, terminal_event,
                            expected_version=current.version,
                            lease_id=task_lease.lease_id,
                            fencing_token=task_lease.fencing_token,
                            lease_now=cancelled_at,
                        )
                    TaskSupervisor(
                        database, cancellation_registry=cancellation_registry,
                    ).handle_event(terminal_event.event_id)
                    return result

                browser.execute = execute_then_cancel
                task_execution = TaskExecutionService(
                    database,
                    TaskLeaseManager(database),
                    executor,
                    cancellation_registry=cancellation_registry,
                )
                with self.assertRaises(ToolExecutionError) as failure:
                    task_execution.run_model_turn(
                        task_id,
                        task_lease.lease_id,
                        task_lease.fencing_token,
                        coordinator,
                        dispatcher,
                        request,
                        compilation_request,
                        counter,
                        lambda _proposal: execution_context,
                        request_ref_factory=lambda _previous, index: f"native-playwright-cancellation-followup-{index}",
                    )
                self.assertEqual(failure.exception.status.value, "outcome_unknown")
                self.assertEqual(len(local_model.calls), 1)
                self.assertEqual(browser._sessions[str(session_id)].page.url, self.url)
                self.assertTrue(cancellation_token.is_cancelled)
                with database.transaction() as unit:
                    operations = unit.list_task_operations(task_id)
                    final_task = unit.get_task(task_id)
                    final_agent = unit.get_agent(agent.agent.contract.agent_id)
                    final_task_lease = unit.get_task_lease(task_lease.lease_id)
                    final_resource = unit.get_resource_lease(resource.lease.lease_id)
                self.assertEqual(len(operations), 1)
                self.assertEqual(operations[0].status.value, "prepared")
                self.assertEqual(final_task.task.state, TaskState.CANCELLED)
                self.assertEqual(final_agent.agent.state, AgentState.DORMANT)
                self.assertEqual(final_task_lease.lease.status.value, "revoked")
                self.assertEqual(final_resource.lease.status.value, "revoked")
                recovery = RecoveryPlanner().inspect(database, task_id)
                self.assertEqual(recovery.disposition, RecoveryDisposition.MANUAL_INTERVENTION)
                self.assertEqual(recovery.unresolved_operation_ids, (operations[0].operation_id,))
            finally:
                browser.close()


    def test_model_proposed_playwright_timeout_lifecycle(self):
        capabilities = ("browser.navigate",)
        now = datetime.now(timezone.utc)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            database = SQLiteDatabase(root / "native-playwright-timeout.sqlite3")
            database.initialize()
            workspace_id = WorkspaceId("workspace-native-playwright-timeout")
            task_id = TaskId("task-native-playwright-timeout")
            tab_id = TabId("tab-native-playwright-timeout")
            execution_id = ExecutionSessionId("session-native-playwright-timeout")
            agent = AgentRuntime(database).ensure_primary_agent(
                workspace_id, tab_id, ConversationId("conversation-native-playwright-timeout"),
            )
            task = Task(
                TaskContract(
                    task_id=task_id, workspace_id=workspace_id,
                    goal="Exercise timeout after a real Playwright side effect",
                    scope="One loopback origin and one isolated Playwright browser context",
                    acceptance_criteria=(AcceptanceCriterion(
                        "fixture-loaded", "The fixture navigation completed",
                        ("operation-succeeded", "post-action-observation"),
                    ),),
                    permissions=capabilities,
                ),
                workflow_id=WorkflowId("workflow-native-playwright-timeout"),
                created_at=now, updated_at=now,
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
                AttemptId("attempt-native-playwright-timeout"), execution_id,
                lease_ttl_seconds=180,
            )
            task_lease = assignment.lease.lease
            browser = PlaywrightBrowserProvider(allowed_origins=(self.origin,), headless=True)
            session_id = browser.open_session(tab_id, execution_id)
            resource_manager = ResourceLeaseManager(database)
            resource = resource_manager.acquire(
                task_id, agent.agent.contract.agent_id,
                task_lease.attempt_id, task_lease.execution_session_id,
                task_lease.lease_id, task_lease.fencing_token,
                ResourceLeaseRequest(
                    browser.resource_id({"session_id": str(session_id)}),
                    ResourceKind.BROWSER_TAB, ResourceAccessMode.EXCLUSIVE,
                ),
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

            cancellation_registry = TaskCancellationRegistry()
            cancellation_token = cancellation_registry.register(task_id)
            clock_value = [datetime.now(timezone.utc)]
            try:
                registry = ToolRegistry()
                browser.register_tools(registry)
                snapshot = registry.freeze()
                policy = PolicyRuntime(PolicyRules(
                    policy_version="native-playwright-timeout-policy-v1",
                    allowed_capabilities=frozenset(capabilities),
                    allowed_origins=frozenset({self.origin}),
                    max_observation_age_seconds=30,
                    max_decision_age_seconds=10,
                ))
                principal = PolicyPrincipal(
                    principal_id="native-playwright-timeout-principal",
                    workspace_id=str(workspace_id),
                    capabilities=frozenset(capabilities),
                    resource_scopes=frozenset({f"workspace:{workspace_id}"}),
                )
                execution_context = ToolExecutionContext(
                    principal=principal,
                    task_lease_id=task_lease.lease_id,
                    task_fencing_token=task_lease.fencing_token,
                    resource_lease_id=resource.lease.lease_id,
                    resource_fencing_token=resource.lease.fencing_token,
                    cancellation_check=lambda: cancellation_token.is_cancelled,
                )
                executor = ToolExecutor(
                    snapshot, policy, TaskLeaseManager(database), resource_manager,
                    database,
                    LocalFilesystemArtifactStorage(root / "artifacts", max_bytes=2_000_000),
                    clock=lambda: clock_value[0],
                )

                model_id = ModelId("native-playwright-timeout-model")
                descriptor = ModelDescriptor(
                    model_id=model_id,
                    provider_ref="deterministic-local-fixture",
                    provider_model_ref="fixture-model",
                    context_window_tokens=2048,
                    max_output_tokens=128,
                    tokenizer_id="playwright-native-fixture-tokenizer",
                    capabilities=(ModelCapability.TEXT_GENERATION, ModelCapability.TOOL_CALLING),
                    input_modalities=(ModelModality.TEXT,),
                    output_modalities=(ModelModality.TEXT,),
                )
                class _LocalModelFixture:
                    provider_ref = "deterministic-local-fixture"

                    def __init__(self):
                        self.calls = []

                    def generate(self, selected_model, request):
                        self.calls.append(request.request_ref)
                        tool_calls = ()
                        text = "The fixture page is loaded."
                        finish_reason = "stop"
                        if not request.tool_history:
                            tool_calls = (ToolCallProposal(
                                "model-proposed-navigation",
                                "browser_navigate_v1",
                                json.dumps(
                                    {"session_id": str(session_id), "url": self_url},
                                    sort_keys=True, separators=(",", ":"),
                                ),
                            ),)
                            text = "Navigate to the approved fixture."
                            finish_reason = "tool_calls"
                        usage = TokenUsageRecord(
                            provider_ref=self.provider_ref,
                            model_ref=selected_model.provider_model_ref,
                            request_ref=request.request_ref,
                            input_tokens=request.context.input_tokens,
                            output_tokens=8,
                            total_tokens=request.context.input_tokens + 8,
                            source=TokenUsageSource.PROVIDER_REPORTED,
                            observed_at=datetime.now(timezone.utc),
                        )
                        return InferenceResponse(
                            request_ref=request.request_ref,
                            model_id=selected_model.model_id,
                            provider_request_ref=f"local-fixture-{len(self.calls)}",
                            output_text=text,
                            finish_reason=finish_reason,
                            usage=usage,
                            received_at=datetime.now(timezone.utc),
                            tool_calls=tool_calls,
                        )

                self_url = self.url
                local_model = _LocalModelFixture()
                models = ModelRegistry()
                models.register(descriptor)
                providers = ProviderRegistry()
                providers.register(local_model)
                dispatcher = InferenceDispatcher(models, providers)

                scope = ScopeRef(ScopeType.WORKSPACE, workspace_id)
                assembly = ContextAssembly(
                    assembly_id=ContextAssemblyId("native-playwright-timeout-assembly"),
                    query_id=ContextQueryId("native-playwright-timeout-query"),
                    scopes=(scope,), facts=(),
                    snapshot_version="native-playwright-timeout-snapshot",
                    assembled_at=now, complete=True,
                )
                compilation_request = ContextCompilationRequest(
                    assembly,
                    ContextBudget(2048, 128, 16),
                    (ContextSegment(
                        "task-goal", ContextLayer.TASK,
                        "Navigate to the explicitly approved loopback browser fixture.",
                        required=True,
                    ),),
                )
                counter = _WordCounter()
                compiled = ContextCompiler().compile(compilation_request, counter)
                request = InferenceRequest(
                    request_ref="native-playwright-timeout-request-1",
                    model_id=model_id,
                    context=compiled,
                    max_output_tokens=128,
                    required_capabilities=(
                        ModelCapability.TEXT_GENERATION, ModelCapability.TOOL_CALLING,
                    ),
                    tools=snapshot.definitions,
                )
                coordinator = NativeToolCallCoordinator(
                    executor, ContextCompiler(), max_calls_per_response=1,
                    max_rounds=2, max_total_calls=2,
                )
                original_execute = browser.execute

                def execute_then_expire_deadline(invocation, *, before_side_effect, side_effect_guard):
                    result = original_execute(
                        invocation, before_side_effect=before_side_effect,
                        side_effect_guard=side_effect_guard,
                    )
                    registration = snapshot.resolve_tool("browser_navigate_v1")
                    clock_value[0] = clock_value[0] + timedelta(seconds=registration.timeout_seconds + 1)
                    return result

                browser.execute = execute_then_expire_deadline
                with self.assertRaises(ToolExecutionError) as failure:
                    coordinator.run(
                        dispatcher, request, compilation_request, counter,
                        lambda _proposal: execution_context,
                        request_ref_factory=lambda _previous, index: f"native-playwright-timeout-followup-{index}",
                    )
                self.assertEqual(failure.exception.status.value, "outcome_unknown")
                self.assertEqual(len(local_model.calls), 1)
                self.assertEqual(browser._sessions[str(session_id)].page.url, self.url)
                with database.transaction() as unit:
                    operations = unit.list_task_operations(task_id)
                self.assertEqual(len(operations), 1)
                self.assertEqual(operations[0].status.value, "outcome_unknown")

                timed_out_at = datetime.now(timezone.utc)
                with database.transaction() as unit:
                    current = unit.get_task(task_id)
                    timed_out = current.task.transition(TaskState.TIMED_OUT, at=timed_out_at)
                    terminal_event = DomainEvent.now(
                        event_type="task.state_changed",
                        sequence=unit.next_task_event_sequence(task_id),
                        payload={"state": timed_out.state.value},
                        workspace_id=workspace_id, task_id=task_id,
                        agent_id=agent.agent.contract.agent_id,
                        execution_session_id=execution_id,
                    )
                    unit.update_task(
                        timed_out, terminal_event,
                        expected_version=current.version,
                        lease_id=task_lease.lease_id,
                        fencing_token=task_lease.fencing_token,
                        lease_now=timed_out_at,
                    )
                TaskSupervisor(
                    database, cancellation_registry=cancellation_registry,
                ).handle_event(terminal_event.event_id)
                self.assertTrue(cancellation_token.is_cancelled)
                with database.transaction() as unit:
                    final_task = unit.get_task(task_id)
                    final_agent = unit.get_agent(agent.agent.contract.agent_id)
                    final_task_lease = unit.get_task_lease(task_lease.lease_id)
                    final_resource = unit.get_resource_lease(resource.lease.lease_id)
                self.assertEqual(final_task.task.state, TaskState.TIMED_OUT)
                self.assertEqual(final_agent.agent.state, AgentState.DORMANT)
                self.assertEqual(final_task_lease.lease.status.value, "revoked")
                self.assertEqual(final_resource.lease.status.value, "revoked")
                recovery = RecoveryPlanner().inspect(database, task_id)
                self.assertEqual(recovery.disposition, RecoveryDisposition.MANUAL_INTERVENTION)
                self.assertEqual(recovery.unresolved_operation_ids, (operations[0].operation_id,))
            finally:
                browser.close()


if __name__ == "__main__":
    unittest.main()
