import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock

from age_new.agent_runtime import AgentRuntime
from age_new.core_runtime import CoreRuntime, CoreRuntimeConfig
from age_new.domain import (
    AcceptanceCriterion,
    ConversationId,
    DomainEvent,
    Task,
    TaskAdmissionEvidence,
    TaskContract,
    TaskId,
    TaskState,
    TabId,
    WorkflowId,
)
from age_new.domain.ids import LeaseId, WorkspaceId
from age_new.persistence import OutboxDispatcher, SQLiteDatabase
from age_new.fair_scheduler import FairTaskScheduler
from age_new.task_assignment import TaskAssignmentService
from age_new.task_leases import TaskLeaseManager
from age_new.task_supervisor import TaskSupervisor, TaskSupervisorTransport
from age_new.task_cancellation import TaskCancellationRegistry


class CoreRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.config = CoreRuntimeConfig(
            database_path=Path("/tmp/age-new.sqlite3"),
            tombstone_journal_path=Path("/tmp/age-new/tombstones.jsonl"),
            extension_id="a" * 32,
            pairing_token="b" * 48,
            workspace_id="workspace-test",
            browser_bridge_port=8766,
        )

    def test_configuration_parses_port_and_does_not_expose_pairing_secret(self):
        config = CoreRuntimeConfig.from_environment({
            "AGE_NEW_DB_PATH": "/tmp/db.sqlite3",
            "AGE_NEW_TOMBSTONE_JOURNAL_PATH": "/tmp/journal/tombstones.jsonl",
            "AGE_NEW_EXTENSION_ID": "a" * 32,
            "AGE_NEW_BROWSER_BRIDGE_TOKEN": "secret-token",
            "AGE_NEW_WORKSPACE_ID": "workspace",
            "AGE_NEW_BROWSER_BRIDGE_PORT": "18766",
            "AGE_NEW_TASK_QUEUE_MAX_SIZE": "42",
            "AGE_NEW_TASK_QUEUE_AGING_INTERVAL_SECONDS": "12.5",
            "AGE_NEW_TASK_LEASE_TTL_SECONDS": "120",
        })
        self.assertEqual(config.browser_bridge_port, 18766)
        self.assertEqual(config.task_queue_max_size, 42)
        self.assertEqual(config.task_queue_aging_interval_seconds, 12.5)
        self.assertEqual(config.task_lease_ttl_seconds, 120)
        self.assertNotIn("secret-token", repr(config))

    def test_configuration_rejects_invalid_port(self):
        values = {
            "AGE_NEW_DB_PATH": "/tmp/db.sqlite3",
            "AGE_NEW_TOMBSTONE_JOURNAL_PATH": "/tmp/journal/tombstones.jsonl",
            "AGE_NEW_EXTENSION_ID": "a" * 32,
            "AGE_NEW_BROWSER_BRIDGE_TOKEN": "secret-token",
            "AGE_NEW_WORKSPACE_ID": "workspace",
            "AGE_NEW_BROWSER_BRIDGE_PORT": "not-a-port",
        }
        with self.assertRaisesRegex(SystemExit, "must be an integer"):
            CoreRuntimeConfig.from_environment(values)
        values["AGE_NEW_BROWSER_BRIDGE_PORT"] = "65536"
        with self.assertRaisesRegex(SystemExit, "between 0 and 65535"):
            CoreRuntimeConfig.from_environment(values)

    def test_configuration_rejects_unbounded_task_scheduler_settings(self):
        values = {
            "AGE_NEW_DB_PATH": "/tmp/db.sqlite3",
            "AGE_NEW_TOMBSTONE_JOURNAL_PATH": "/tmp/journal/tombstones.jsonl",
            "AGE_NEW_EXTENSION_ID": "a" * 32,
            "AGE_NEW_BROWSER_BRIDGE_TOKEN": "secret-token",
            "AGE_NEW_WORKSPACE_ID": "workspace",
            "AGE_NEW_TASK_QUEUE_MAX_SIZE": "0",
        }
        with self.assertRaisesRegex(SystemExit, "task_queue_max_size"):
            CoreRuntimeConfig.from_environment(values)
        values["AGE_NEW_TASK_QUEUE_MAX_SIZE"] = "10"
        values["AGE_NEW_TASK_QUEUE_AGING_INTERVAL_SECONDS"] = "nan"
        with self.assertRaisesRegex(SystemExit, "aging_interval"):
            CoreRuntimeConfig.from_environment(values)

    def test_startup_orders_journal_database_recovery_and_listener(self):
        events = []
        database = Mock()
        server = Mock()

        def journal_factory(path):
            events.append(("journal", path))
            return "journal"

        def database_factory(path, *, tombstone_journal):
            events.append(("database", path, tombstone_journal))
            return database

        def recovery(value):
            events.append(("recovery", value))
            self.assertIs(value, database)

        def server_factory(value, **kwargs):
            events.append(("server", value, kwargs))
            return server

        runtime = CoreRuntime(
            self.config,
            journal_factory=journal_factory,
            database_factory=database_factory,
            recovery=recovery,
            server_factory=server_factory,
        )
        self.assertEqual(runtime.health(), {"status": "stopped"})
        self.assertIs(runtime.start(), server)
        self.assertEqual(runtime.health(), {"status": "ready"})
        self.assertEqual([event[0] for event in events], [
            "journal", "database", "recovery", "server",
        ])
        database.initialize.assert_called_once()
        self.assertEqual(events[-1][2]["port"], 8766)
        self.assertEqual(events[-1][2]["workspace_id"].value, "workspace-test")
        self.assertEqual(events[-1][2]["health_provider"](), {"status": "ready"})
        runtime.close()
        self.assertEqual(runtime.health(), {"status": "stopped"})

    def test_runtime_composes_shared_agent_and_task_services_after_recovery(self):
        with TemporaryDirectory() as temporary:
            database = SQLiteDatabase(Path(temporary) / "runtime.sqlite3")
            server = Mock()
            observed = {}

            def server_factory(value, **kwargs):
                observed.update(kwargs)
                self.assertIs(value, database)
                return server

            runtime = CoreRuntime(
                self.config,
                journal_factory=lambda path: object(),
                database_factory=lambda path, **kwargs: database,
                recovery=lambda value: None,
                server_factory=server_factory,
            )
            with self.assertRaisesRegex(RuntimeError, "unavailable"):
                _ = runtime.services

            runtime.start()
            services = runtime.services
            self.assertIsInstance(services.agent_runtime, AgentRuntime)
            self.assertIsInstance(services.task_assignment, TaskAssignmentService)
            self.assertIsInstance(services.task_supervisor, TaskSupervisor)
            self.assertIsInstance(services.supervisor_transport, TaskSupervisorTransport)
            self.assertIs(services.agent_runtime.database, database)
            self.assertIs(services.task_assignment.database, database)
            self.assertIs(services.task_supervisor.database, database)
            self.assertIs(services.supervisor_transport.supervisor, services.task_supervisor)
            self.assertIsInstance(services.task_lease_manager, TaskLeaseManager)
            self.assertIs(services.task_lease_manager.database, database)
            self.assertIsInstance(services.task_cancellation_registry, TaskCancellationRegistry)
            self.assertIs(services.task_supervisor.cancellation_registry, services.task_cancellation_registry)
            self.assertIsNone(services.task_execution)
            self.assertIsNone(services.task_admission)
            self.assertIsInstance(services.task_scheduler, FairTaskScheduler)
            self.assertIsInstance(services.outbox_dispatcher, OutboxDispatcher)
            self.assertIs(services.outbox_dispatcher.database, database)
            self.assertEqual(services.outbox_dispatcher.destinations, (TaskSupervisorTransport.DESTINATION,))
            with self.assertRaisesRegex(RuntimeError, "explicitly configured"):
                runtime.admit_once()
            self.assertIs(observed["runtime_services"], services)
            runtime.close()
            with self.assertRaisesRegex(RuntimeError, "unavailable"):
                _ = runtime.services

    def test_runtime_composes_explicit_task_execution_with_shared_executor_dependencies(self):
        with TemporaryDirectory() as temporary:
            database = SQLiteDatabase(Path(temporary) / "runtime.sqlite3")
            server = Mock()
            captured = {}

            class Executor:
                def __init__(self, db, task_leases):
                    self.database = db
                    self.task_lease_manager = task_leases
                    self.execute = Mock(return_value="executed")

            def executor_factory(db, task_leases):
                captured["database"] = db
                captured["task_leases"] = task_leases
                return Executor(db, task_leases)

            runtime = CoreRuntime(
                self.config,
                journal_factory=lambda path: object(),
                database_factory=lambda path, **kwargs: database,
                recovery=lambda value: None,
                server_factory=lambda value, **kwargs: server,
                tool_executor_factory=executor_factory,
            )
            runtime.start()
            services = runtime.services
            self.assertIs(captured["database"], database)
            self.assertIs(captured["task_leases"], services.task_lease_manager)
            self.assertIsNotNone(services.task_execution)
            self.assertIs(services.task_execution.database, database)
            self.assertIs(services.task_execution.task_lease_manager, services.task_lease_manager)
            self.assertIs(services.task_execution.cancellation_registry, services.task_cancellation_registry)
            self.assertIs(services.task_supervisor.cancellation_registry, services.task_execution.cancellation_registry)
            runtime.close()
            with self.assertRaisesRegex(RuntimeError, "unavailable"):
                _ = runtime.services

    def test_invalid_tool_executor_composition_prevents_listener_construction(self):
        with TemporaryDirectory() as temporary:
            database = SQLiteDatabase(Path(temporary) / "runtime.sqlite3")
            server_factory = Mock()

            class WrongExecutor:
                database = object()
                task_lease_manager = object()

                def execute(self, *args, **kwargs):
                    return None

            runtime = CoreRuntime(
                self.config,
                journal_factory=lambda path: object(),
                database_factory=lambda path, **kwargs: database,
                recovery=lambda value: None,
                server_factory=server_factory,
                tool_executor_factory=lambda db, leases: WrongExecutor(),
            )
            with self.assertRaisesRegex(ValueError, "Core Runtime database"):
                runtime.start()
            self.assertEqual(runtime.health(), {"status": "failed"})
            server_factory.assert_not_called()

    def test_runtime_composition_failure_prevents_listener_construction(self):
        class DatabaseWithoutTransactions:
            def initialize(self):
                return None

        database = DatabaseWithoutTransactions()
        server_factory = Mock()
        runtime = CoreRuntime(
            self.config,
            journal_factory=lambda path: object(),
            database_factory=lambda path, **kwargs: database,
            recovery=lambda value: None,
            server_factory=server_factory,
        )
        with self.assertRaisesRegex(TypeError, "database must provide transaction"):
            runtime.start()
        self.assertEqual(runtime.health(), {"status": "failed"})
        server_factory.assert_not_called()

    def test_health_reports_starting_during_server_composition(self):
        server = Mock()

        def server_factory(database, **kwargs):
            self.assertEqual(kwargs["health_provider"](), {"status": "starting"})
            return server

        runtime = CoreRuntime(
            self.config,
            journal_factory=lambda path: object(),
            database_factory=lambda path, **kwargs: Mock(),
            recovery=lambda database: None,
            server_factory=server_factory,
        )
        runtime.start()
        self.assertEqual(runtime.health(), {"status": "ready"})
        runtime.close()
        self.assertEqual(runtime.health(), {"status": "stopped"})

    def test_recovery_failure_prevents_listener_construction(self):
        database = Mock()
        server_factory = Mock()
        runtime = CoreRuntime(
            self.config,
            journal_factory=lambda path: object(),
            database_factory=lambda path, **kwargs: database,
            recovery=Mock(side_effect=RuntimeError("recovery failed")),
            server_factory=server_factory,
        )
        with self.assertRaisesRegex(RuntimeError, "recovery failed"):
            runtime.start()
        self.assertEqual(runtime.health(), {"status": "failed"})
        database.initialize.assert_called_once()
        server_factory.assert_not_called()

    def test_serve_forever_closes_listener_after_interrupt(self):
        server = Mock()
        server.serve_forever.side_effect = KeyboardInterrupt
        runtime = CoreRuntime(
            self.config,
            journal_factory=lambda path: object(),
            database_factory=lambda path, **kwargs: Mock(),
            recovery=lambda database: None,
            server_factory=lambda database, **kwargs: server,
        )
        runtime.serve_forever()
        server.server_close.assert_called_once()
        runtime.close()
        server.server_close.assert_called_once()


    def test_core_runtime_composed_execution_service_runs_fenced_task_to_verified_terminal(self):
        from age_new.domain import CriterionVerification, VerificationStatus

        with TemporaryDirectory() as temporary:
            database = SQLiteDatabase(Path(temporary) / "runtime-execution.sqlite3")
            database.initialize()
            workspace_id = WorkspaceId(self.config.workspace_id)
            task_id = TaskId("task-core-runtime-e2e")
            agent = AgentRuntime(database).ensure_primary_agent(
                workspace_id, TabId("tab-core-runtime-e2e"),
                ConversationId("conversation-core-runtime-e2e"),
            )
            now = datetime.now(timezone.utc)
            task = Task(
                TaskContract(
                    task_id=task_id,
                    workspace_id=workspace_id,
                    goal="Complete one bounded task through CoreRuntime composition",
                    created_by_principal_id="core-runtime-e2e-principal",
                    scope="Synthetic local test; no external side effects",
                    acceptance_criteria=(
                        AcceptanceCriterion(
                            "verified", "Independent verification passes", ("test-evidence",),
                        ),
                    ),
                    permissions=(),
                ),
                workflow_id=WorkflowId("workflow-core-runtime-e2e"),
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

            class TestAdmissionGate:
                def __init__(self):
                    self.released = []

                def evaluate(self, record):
                    evaluated_at = datetime.now(timezone.utc)
                    return TaskAdmissionEvidence(
                        task_id=record.task.contract.task_id,
                        workspace_id=record.task.contract.workspace_id,
                        task_version=record.version,
                        policy_decision_ref="policy:core-runtime-e2e",
                        resource_reservation_ref="resource:core-runtime-e2e",
                        evaluated_at=evaluated_at,
                        expires_at=evaluated_at + timedelta(seconds=30),
                    )

                def renew(self, evidence, *, expires_at):
                    return TaskAdmissionEvidence(
                        task_id=evidence.task_id,
                        workspace_id=evidence.workspace_id,
                        task_version=evidence.task_version,
                        policy_decision_ref=evidence.policy_decision_ref,
                        resource_reservation_ref="resource:core-runtime-e2e:renewed",
                        evaluated_at=datetime.now(timezone.utc),
                        expires_at=expires_at,
                    )

                def release(self, evidence):
                    if evidence.resource_reservation_ref not in {
                        item.resource_reservation_ref for item in self.released
                    }:
                        self.released.append(evidence)

            class TestExecutor:
                def __init__(self, db, leases):
                    self.database = db
                    self.task_lease_manager = leases

                def execute(self, *args, **kwargs):
                    raise AssertionError("No tool side effect is expected in this lifecycle test")

            gate = TestAdmissionGate()
            server = Mock()
            runtime = CoreRuntime(
                self.config,
                journal_factory=lambda path: object(),
                database_factory=lambda path, **kwargs: database,
                recovery=lambda value: None,
                server_factory=lambda value, **kwargs: server,
                tool_executor_factory=lambda db, leases: TestExecutor(db, leases),
                task_admission_gate=gate,
            )
            runtime.start()
            try:
                services = runtime.services
                execution = services.task_execution
                self.assertIsNotNone(execution)
                self.assertIs(services.task_admission.database, database)
                self.assertIs(execution.database, database)
                self.assertIs(execution.task_lease_manager, services.task_lease_manager)
                self.assertIs(execution.tool_executor.database, database)
                self.assertIs(execution.tool_executor.task_lease_manager, services.task_lease_manager)
                self.assertEqual(len(services.task_scheduler), 1)

                admission = runtime.admit_once()
                self.assertEqual(admission.status.value, "assigned")
                self.assertEqual(admission.assignment.task.task.state, TaskState.ASSIGNED)
                self.assertEqual(
                    admission.assignment.agent.agent.contract.agent_id,
                    agent.agent.contract.agent_id,
                )
                lease = admission.assignment.lease.lease

                started = execution.start(task_id, lease.lease_id, lease.fencing_token)
                self.assertEqual(started.task.state, TaskState.RUNNING)
                before_invalid_heartbeat = runtime.services.task_lease_manager.validate(
                    lease.lease_id, lease.fencing_token,
                )
                with self.assertRaisesRegex(ValueError, "expire before required_until"):
                    runtime.heartbeat_task_and_renew_admission(
                        lease.lease_id, lease.fencing_token,
                        admission.admission_evidence,
                        task_lease_ttl_seconds=90,
                        admission_expires_at=datetime.now(timezone.utc) + timedelta(days=2),
                    )
                after_invalid_heartbeat = runtime.services.task_lease_manager.validate(
                    lease.lease_id, lease.fencing_token,
                )
                self.assertEqual(
                    after_invalid_heartbeat.lease.version,
                    before_invalid_heartbeat.lease.version,
                )
                self.assertEqual(
                    after_invalid_heartbeat.lease.expires_at,
                    before_invalid_heartbeat.lease.expires_at,
                )
                with self.assertRaises(Exception):
                    runtime.heartbeat_task_and_renew_admission(
                        lease.lease_id, lease.fencing_token + 1,
                        admission.admission_evidence,
                        task_lease_ttl_seconds=90,
                        admission_expires_at=admission.admission_evidence.expires_at + timedelta(seconds=15),
                    )
                renewed_lease, renewed_evidence = runtime.heartbeat_task_and_renew_admission(
                    lease.lease_id, lease.fencing_token,
                    admission.admission_evidence,
                    task_lease_ttl_seconds=90,
                    admission_expires_at=admission.admission_evidence.expires_at + timedelta(seconds=15),
                )
                self.assertEqual(renewed_lease.lease.fencing_token, lease.fencing_token)
                self.assertGreater(renewed_lease.lease.expires_at, lease.expires_at)
                self.assertLessEqual(renewed_evidence.expires_at, renewed_lease.lease.expires_at)
                running_dispatch = runtime.dispatch_once()
                self.assertEqual((running_dispatch.claimed, running_dispatch.delivered), (1, 1))
                self.assertEqual(gate.released, [])

                verification = CriterionVerification(
                    "verified", VerificationStatus.PASSED,
                    ("test-evidence",), "independent-core-runtime-verifier",
                    datetime.now(timezone.utc),
                )
                completed = execution.complete(
                    task_id, lease.lease_id, lease.fencing_token, (verification,),
                )
                self.assertEqual(completed.task.state, TaskState.SUCCEEDED)
                self.assertTrue(completed.task.side_effects_reconciled)
                terminal_dispatch = runtime.dispatch_once()
                self.assertGreaterEqual(terminal_dispatch.delivered, 1)
                self.assertEqual(terminal_dispatch.claimed, terminal_dispatch.delivered)
                self.assertEqual(terminal_dispatch.deferred, 0)
                self.assertEqual(gate.released, [renewed_evidence])

                with database.transaction() as unit:
                    durable = unit.get_task(task_id)
                    durable_lease = unit.get_task_lease(lease.lease_id)
                self.assertEqual(durable.task.state, TaskState.SUCCEEDED)
                self.assertEqual(durable_lease.lease.status.value, "revoked")
            finally:
                runtime.close()


    def test_core_runtime_dispatches_durable_supervisor_outbox_events(self):
        with TemporaryDirectory() as temporary:
            database = SQLiteDatabase(Path(temporary) / "runtime-outbox.sqlite3")
            database.initialize()
            workspace_id = WorkspaceId(self.config.workspace_id)
            task_id = TaskId("runtime-outbox-task")
            task = Task(
                TaskContract(
                    task_id=task_id,
                    workspace_id=workspace_id,
                    goal="Exercise the composed Supervisor Outbox path",
                    scope="Synthetic local test",
                    acceptance_criteria=(
                        AcceptanceCriterion("required", "Complete", ("test",)),
                    ),
                ),
                workflow_id=WorkflowId("runtime-outbox-workflow"),
            )
            event = DomainEvent.now(
                event_type="task.created",
                sequence=1,
                payload={"state": task.state.value},
                workspace_id=workspace_id,
                task_id=task_id,
            )
            with database.transaction() as unit:
                unit.create_task(
                    task,
                    event,
                    outbox_destinations=(TaskSupervisorTransport.DESTINATION,),
                )
            runtime = CoreRuntime(
                self.config,
                journal_factory=lambda path: object(),
                database_factory=lambda path, **kwargs: database,
                recovery=lambda value: None,
                server_factory=lambda value, **kwargs: Mock(),
            )
            runtime.start()
            try:
                result = runtime.dispatch_once()
                self.assertEqual((result.claimed, result.delivered, result.deferred), (1, 1, 0))
                with database.transaction() as unit:
                    decision = unit.get_supervisor_decision(event.event_id)
                self.assertIsNotNone(decision)
                self.assertEqual(decision.decision.action.value, "not_ready")
            finally:
                runtime.close()

    def test_core_runtime_rehydrates_and_admits_ready_task_only_with_explicit_gate(self):
        with TemporaryDirectory() as temporary:
            database = SQLiteDatabase(Path(temporary) / "runtime-admission.sqlite3")
            database.initialize()
            workspace_id = WorkspaceId(self.config.workspace_id)
            task_id = TaskId("runtime-admission-task")
            now = datetime.now(timezone.utc)
            agent = AgentRuntime(database).ensure_primary_agent(
                workspace_id,
                TabId("runtime-admission-tab"),
                ConversationId("runtime-admission-conversation"),
                capability_refs=("browser.read",),
            )
            task = Task(
                TaskContract(
                    task_id=task_id,
                    workspace_id=workspace_id,
                    goal="Admit a ready task through CoreRuntime",
                    created_by_principal_id="core-runtime-admission-principal",
                    scope="Synthetic local test",
                    acceptance_criteria=(
                        AcceptanceCriterion("required", "Complete", ("test",)),
                    ),
                    required_capabilities=("browser.read",),
                ),
                workflow_id=WorkflowId("runtime-admission-workflow"),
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
                ready_event = DomainEvent.now(
                    event_type="task.state_changed",
                    sequence=unit.next_task_event_sequence(task_id),
                    payload={"state": ready.state.value},
                    workspace_id=workspace_id, task_id=task_id,
                )
                unit.update_task(
                    ready,
                    ready_event,
                    expected_version=current.version,
                    outbox_destinations=(TaskSupervisorTransport.DESTINATION,),
                )

            class TestAdmissionGate:
                def __init__(self):
                    self.released = []

                def evaluate(self, record):
                    evaluated_at = datetime.now(timezone.utc)
                    return TaskAdmissionEvidence(
                        task_id=record.task.contract.task_id,
                        workspace_id=record.task.contract.workspace_id,
                        task_version=record.version,
                        policy_decision_ref="policy:core-runtime-test",
                        resource_reservation_ref="resource:core-runtime-test",
                        evaluated_at=evaluated_at,
                        expires_at=evaluated_at + timedelta(minutes=2),
                    )

                def release(self, evidence):
                    self.released.append(evidence)

            gate = TestAdmissionGate()
            runtime = CoreRuntime(
                self.config,
                journal_factory=lambda path: object(),
                database_factory=lambda path, **kwargs: database,
                recovery=lambda value: None,
                server_factory=lambda value, **kwargs: Mock(),
                task_admission_gate=gate,
            )
            runtime.start()
            try:
                services = runtime.services
                self.assertIsNotNone(services.task_admission)
                self.assertEqual(len(services.task_scheduler), 1)
                dispatch = runtime.dispatch_once()
                self.assertEqual((dispatch.claimed, dispatch.delivered), (1, 1))
                with database.transaction() as unit:
                    decision = unit.get_supervisor_decision(ready_event.event_id)
                self.assertEqual(decision.decision.action.value, "ready_for_admission")
                self.assertEqual(len(services.task_scheduler), 1)
                result = runtime.admit_once()
                self.assertEqual(result.status.value, "assigned")
                self.assertEqual(result.assignment.task.task.state, TaskState.ASSIGNED)
                self.assertEqual(result.assignment.agent.agent.contract.agent_id, agent.agent.contract.agent_id)
                self.assertLessEqual(
                    result.assignment.lease.lease.expires_at,
                    result.admission_evidence.expires_at,
                )
                runtime.release_admission_reservation(result.admission_evidence)
                self.assertEqual(gate.released, [result.admission_evidence])
            finally:
                runtime.close()


if __name__ == "__main__":
    unittest.main()
